from __future__ import annotations

from pathlib import Path

import pytest

from autocoder.config import load_config


def test_load_config_defaults_to_empty_allowlist_and_mentions(tmp_path: Path) -> None:
    cfg = load_config(
        global_path=tmp_path / "global.toml",
        repo_path=tmp_path / "repo.toml",
    )

    assert cfg.allowed_github_logins == ()
    assert cfg.mentions == ()


def test_load_config_repo_overrides_global_login_lists(tmp_path: Path) -> None:
    global_path = tmp_path / "global.toml"
    repo_path = tmp_path / "repo.toml"
    global_path.write_text(
        '\n'.join(
            [
                'allowed_github_logins = ["@alice", "bob"]',
                'mentions = ["@alice"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    repo_path.write_text(
        '\n'.join(
            [
                'allowed_github_logins = ["@carol", "carol", ""]',
                'mentions = ["@dave"]',
                "",
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(global_path=global_path, repo_path=repo_path)

    assert cfg.allowed_github_logins == ("carol",)
    assert cfg.mentions == ("dave",)


@pytest.mark.parametrize(
    "line",
    [
        "allowed_github_logins = 3",
        'allowed_github_logins = ["alice", 3]',
        "mentions = true",
    ],
)
def test_load_config_rejects_invalid_login_lists(tmp_path: Path, line: str) -> None:
    global_path = tmp_path / "global.toml"
    global_path.write_text(line + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="invalid config key"):
        load_config(global_path=global_path, repo_path=tmp_path / "repo.toml")


def test_sandbox_defaults_safe_and_requires_valid_opt_in(tmp_path):
    path = tmp_path / 'config.toml'
    assert load_config(global_path=path, repo_path=path).codex_sandbox == 'workspace-write'
    path.write_text('codex_sandbox = "danger-full-access"\n')
    assert load_config(global_path=path, repo_path=path).codex_sandbox == 'danger-full-access'
    path.write_text('codex_sandbox = "invalid"\n')
    with pytest.raises(ValueError, match=r'codex_sandbox.*config\.toml'):
        load_config(global_path=path, repo_path=path)


def test_load_config_rejects_unknown_keys_in_global_and_repo(tmp_path: Path) -> None:
    global_path = tmp_path / "global.toml"
    repo_path = tmp_path / "repo.toml"

    global_path.write_text('allowed_github_logins = ["alice"]\nunknown_flag = true\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"unknown config key\(s\).*global\.toml.*unknown_flag.*allowed_github_logins"):
        load_config(global_path=global_path, repo_path=repo_path)

    global_path.write_text('allowed_github_logins = ["alice"]\n', encoding="utf-8")
    repo_path.write_text('codex_sandbx = "workspace-write"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"unknown config key\(s\).*repo\.toml.*codex_sandbx.*codex_sandbox"):
        load_config(global_path=global_path, repo_path=repo_path)


def test_load_config_wraps_toml_decode_error_as_value_error(tmp_path: Path) -> None:
    global_path = tmp_path / "global.toml"
    global_path.write_text('allowed_github_logins = ["unterminated\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"invalid TOML in .*global\.toml"):
        load_config(global_path=global_path, repo_path=tmp_path / "repo.toml")
