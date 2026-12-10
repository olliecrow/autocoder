from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_git_merge import _git
from test_git_merge import repo as repo

ROOT = Path(__file__).resolve().parents[1]


def scan(path):
    return subprocess.run(["bash", str(ROOT / "scripts/security/check-sensitive-text.sh"), str(path)],
                          capture_output=True)


@pytest.mark.parametrize("text,allowed", [
    ("/Users/" + "YOU/project", True),
    ("/home/" + "user/project", True),
    ("/Users/" + "YOUNG/project", False),
    ("/home/" + "userbob/project", False),
    ("/Users/" + "YOU /home/" + "someone/project", False),
    ("C:" + "\\Users\\someone\\project", False),
    ("C:" + "/Users/" + "someone/project", False),
])
def test_path_policy_checks_each_complete_match(tmp_path, text, allowed):
    target = tmp_path / "input"
    target.write_text(text)
    assert (scan(target).returncode == 0) == allowed


def test_missing_policy_input_fails(tmp_path):
    assert scan(tmp_path / "absent").returncode != 0


@pytest.mark.parametrize("text,blocked", [
    ("sk-ant-oat01-" + "a" * 20, True),
    ("sk-ant-api03-" + "b" * 20, True),
    ("sk-proj-" + "c" * 20, True),
    ("eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + "." + "c" * 10, True),
    ("ghp_" + "a" * 20, True),
    ("gho_" + "a" * 20, True),
    ("ghu_" + "a" * 20, True),
    ("ghs_" + "a" * 20, True),
    ("ghr_" + "a" * 20, True),
    ("github_pat_" + "a" * 20, True),
    ("sk-projection-matrix-helper", False),
    ("eyJ" + "abc.eyJ" + "abc.abc", False),
    ("sk-" + "a" * 19, False),
])
def test_shell_policy_matches_provider_tokens_and_not_ordinary_identifiers(tmp_path, text, blocked):
    target = tmp_path / "input"
    target.write_text("value " + text + "\n", encoding="utf-8")
    assert (scan(target).returncode != 0) is blocked


# Built at runtime so this file does not contain a contiguous token.
_BOUNDARY_LINES = {
    "task-sha": ("task-" + "ab" * 20, False),
    "mask-hash": ("mask-" + "a1b2c3d4" + "e5f6g7h8" + "i9j0k1", False),
    "risk-proj": ("risk-" + "proj-management-dashboard-v2", False),
    "line-sk": ("sk-" + "a" * 20, True),
    "line-sk-proj": ("sk-proj-" + "c" * 20, True),
    "line-sk-ant-oat": ("sk-ant-oat01-" + "a" * 20, True),
    "line-sk-ant-api": ("sk-ant-api03-" + "b" * 20, True),
    "line-jwt": ("eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + "." + "c" * 10, True),
    "line-ghp": ("ghp_" + "a" * 20, True),
    "line-gho": ("gho_" + "a" * 20, True),
    "line-ghu": ("ghu_" + "a" * 20, True),
    "line-ghs": ("ghs_" + "a" * 20, True),
    "line-ghr": ("ghr_" + "a" * 20, True),
    "line-pat": ("github_pat_" + "a" * 20, True),
    "line-akia": ("AKIA" + "A" * 16, True),
    "equals-ghp": ("TOKEN=" + "ghp_" + "a" * 20, True),
    "quote-ant": ('"' + "sk-ant-api03-" + "b" * 20 + '"', True),
    "space-pat": ("x github_pat_" + "a" * 20, True),
    "bearer-jwt": ("Bearer " + "eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + "." + "c" * 10, True),
}


@pytest.mark.parametrize("case_id", sorted(_BOUNDARY_LINES))
def test_known_token_needs_a_left_boundary(tmp_path, case_id):
    text, blocked = _BOUNDARY_LINES[case_id]
    target = tmp_path / "input"
    target.write_text(text + "\n", encoding="utf-8")
    result = scan(target)
    assert (result.returncode != 0) is blocked
    out = result.stdout.decode()
    err = result.stderr.decode()
    if text in out or text in err:
        raise AssertionError("scanner printed a matched value")
    if blocked:
        assert "rule=known-token" in err
        assert "input" in err
        assert "on line(s): 1" in err


def setup_scripts(repo):
    shutil.copytree(ROOT / "scripts", repo / "scripts")
    return repo / "scripts/security/check-push-range.sh"


def check_range(repo, script, base, tip):
    return subprocess.run(["bash", str(script), "--from", base, "--to", tip],
                          cwd=repo, capture_output=True)


@pytest.mark.parametrize("invalid_base", [True, False])
def test_bad_revision_fails_closed(repo, invalid_base):
    script = setup_scripts(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    invalid = "a" * 40
    result = check_range(repo, script, invalid if invalid_base else head, head if invalid_base else invalid)
    assert result.returncode != 0


def test_push_range_scans_file_diffs_and_plus_lines(repo):
    script = setup_scripts(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "bad").write_text("++ local: /home/" + "someone/project\n")
    _git(repo, "add", "bad")
    _git(repo, "commit", "-qm", "change")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    assert check_range(repo, script, base, tip).returncode != 0


def run_ci_range(repo, tmp_path, *, event, before, tip, scanner=None, report="INF 1 commits scanned."):
    """Run the CI wrapper with a fake gitleaks that records its arguments, or a real scanner."""
    fakebin = tmp_path / "bin"
    fakebin.mkdir(exist_ok=True)
    fake = fakebin / "gitleaks"
    script = '#!/bin/sh\nprintf "%s\\n" "$@" > "$SCAN_ARGS"\n'
    if report:
        script += "cat >&2 <<'EOF'\n" + report + "\nEOF\n"
    if scanner:
        script += scanner.rstrip() + "\n"
    fake.write_text(script)
    fake.chmod(0o700)
    args_file = tmp_path / "args"
    env = {**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
           "GITHUB_EVENT_NAME": event, "PUSH_BEFORE_SHA": before,
           "GITHUB_SHA": tip, "SCAN_ARGS": str(args_file)}
    result = subprocess.run(["bash", "scripts/security/check-ci-range.sh"], cwd=repo, env=env,
                            capture_output=True)
    return result, args_file.read_text() if args_file.exists() else ""


def commit_bad_ancestor(repo):
    (repo / "bad").write_text("/home/" + "someone/project\n")
    _git(repo, "add", "bad")
    _git(repo, "commit", "-qm", "change")
    (repo / "later").write_text("clean\n")
    _git(repo, "add", "later")
    _git(repo, "commit", "-qm", "later")
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("event,before", [("schedule", ""), ("push", ""), ("push", "0" * 40), ("push", "b" * 40)])
def test_ci_missing_base_scans_full_history_as_text(repo, event, before, tmp_path):
    setup_scripts(repo)
    tip = commit_bad_ancestor(repo)  # the secret is below the tip
    result, args = run_ci_range(repo, tmp_path, event=event, before=before, tip=tip)
    assert result.returncode != 0  # shell scan backs up the gitleaks home-path blind spot
    assert "--log-opts=--text --no-ext-diff --no-textconv --diff-merges=first-parent " + tip + "\n" in args
    assert 'cron: "23 6 * * 1"' in (ROOT / ".github/workflows/security-policy.yml").read_text()


@pytest.mark.parametrize("hide", ["nul", "diffattr"])
def test_push_range_scans_binary_and_diff_disabled_files(repo, hide):
    script = setup_scripts(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    content = b"local: /home/" + b"someone/project\n"
    if hide == "nul":
        content += b"\x00"
    else:
        (repo / ".gitattributes").write_text("f.txt -diff\n")
    (repo / "f.txt").write_bytes(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    assert check_range(repo, script, base, tip).returncode != 0


def test_push_range_without_base_scans_every_reachable_commit(repo):
    script = setup_scripts(repo)
    tip = commit_bad_ancestor(repo)
    # A remote-tracking ref at the tip used to hide every commit from a zero-base scan.
    _git(repo, "update-ref", "refs/remotes/origin/main", tip)
    assert check_range(repo, script, "0" * 40, tip).returncode != 0


def test_push_range_scans_paths(repo):
    script = setup_scripts(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / ("ghp_" + "A" * 30)).write_text("clean\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    assert check_range(repo, script, base, tip).returncode != 0


@pytest.mark.parametrize("hide", ["nul", "diffattr"])
def test_ci_gitleaks_scans_binary_and_diff_disabled_files(repo, hide, tmp_path):
    scanner = shutil.which("gitleaks")
    if scanner is None:
        pytest.skip("gitleaks is checked in security CI")
    setup_scripts(repo)
    shutil.copy(ROOT / ".gitleaks.toml", repo / ".gitleaks.toml")
    base = _git(repo, "rev-parse", "HEAD").strip()
    content = b"token: ghp_" + b"A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8" + b"\n"
    if hide == "nul":
        content += b"\x00"
    else:
        (repo / ".gitattributes").write_text("f.txt -diff\n")
    (repo / "f.txt").write_bytes(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    # The fake records arguments, then runs the real scanner with them.
    result, _ = run_ci_range(repo, tmp_path, event="push", before=base, tip=tip,
                             scanner=f'exec "{scanner}" "$@"')
    assert result.returncode != 0
    assert b"leaks found" in result.stdout + result.stderr


@pytest.mark.parametrize("level", ["ERR", "FTL"])
def test_ci_rejects_gitleaks_error_log_with_zero_commits(repo, tmp_path, level):
    setup_scripts(repo)
    tip = _git(repo, "rev-parse", "HEAD").strip()
    result, _args = run_ci_range(
        repo, tmp_path, event="push", before="0" * 40, tip=tip,
        report=f"{level} simulated git scan failure\nINF 0 commits scanned.",
        scanner="exit 0",
    )
    assert result.returncode != 0


def test_ci_preserves_gitleaks_nonzero_exit(repo, tmp_path):
    setup_scripts(repo)
    tip = _git(repo, "rev-parse", "HEAD").strip()
    result, _args = run_ci_range(
        repo, tmp_path, event="push", before="0" * 40, tip=tip, scanner="exit 3",
    )
    assert result.returncode == 3


def test_ci_accepts_a_completed_nonempty_scan(repo, tmp_path):
    setup_scripts(repo)
    (repo / "clean.txt").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "clean.txt")
    _git(repo, "commit", "-qm", "clean")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    result, _args = run_ci_range(
        repo, tmp_path, event="push", before=base, tip=tip,
        report="WRN unknown note\nINF Unknown SCM platform\nINF 2 commits scanned.",
    )
    assert result.returncode == 0


def test_ci_empty_range_accepts_zero_scanned_commits(repo, tmp_path):
    setup_scripts(repo)
    tip = _git(repo, "rev-parse", "HEAD").strip()
    result, _args = run_ci_range(
        repo, tmp_path, event="push", before=tip, tip=tip,
        report="INF 0 commits scanned.",
    )
    assert result.returncode == 0


@pytest.mark.parametrize("change", ["delete", "rename", "mode", "empty"])
@pytest.mark.parametrize("real_scanner", [False, True])
def test_ci_accepts_zero_scanned_commits_without_added_lines(repo, tmp_path, change, real_scanner):
    setup_scripts(repo)
    shutil.copy(ROOT / ".gitleaks.toml", repo / ".gitleaks.toml")
    base = _git(repo, "rev-parse", "HEAD").strip()
    if change == "delete":
        (repo / "f.txt").unlink()
        _git(repo, "add", "-u")
    elif change == "rename":
        (repo / "f.txt").rename(repo / "renamed.txt")
        _git(repo, "add", "f.txt", "renamed.txt")
    elif change == "mode":
        _git(repo, "update-index", "--chmod=+x", "f.txt")
    _git(repo, "commit", "--allow-empty", "-qm", "no added lines")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    scanner = None
    if real_scanner:
        scanner = shutil.which("gitleaks")
        if scanner is None:
            pytest.skip("gitleaks is checked in security CI")
        scanner = f'exec "{scanner}" "$@"'
    result, _ = run_ci_range(
        repo, tmp_path, event="push", before=base, tip=tip, scanner=scanner,
        report="" if real_scanner else "INF 0 commits scanned.\nINF no leaks found",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert b"0 commits scanned" in result.stdout


@pytest.mark.parametrize("change", ["text", "nul", "diffattr", "later_deleted"])
def test_ci_rejects_zero_scanned_commits_when_range_adds_lines(repo, tmp_path, change):
    setup_scripts(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "new.txt").write_bytes(b"added\n" + (b"\x00" if change == "nul" else b""))
    if change == "diffattr":
        (repo / ".gitattributes").write_text("new.txt -diff\n")
        _git(repo, "add", ".gitattributes")
    _git(repo, "add", "new.txt")
    _git(repo, "commit", "-qm", "addition")
    if change == "later_deleted":
        (repo / "new.txt").unlink()
        _git(repo, "add", "-u")
        _git(repo, "commit", "-qm", "deletion")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    result, _ = run_ci_range(repo, tmp_path, event="push", before=base, tip=tip,
                             report="INF 0 commits scanned.\nINF no leaks found")
    assert result.returncode != 0


def test_gitleaks_path_allowlist_is_per_secret_and_anchored(tmp_path):
    import tomllib
    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text())
    rules = {rule["id"]: rule for rule in config["rules"]}
    assert set(rules) == {"local-system-paths", "local-windows-paths"}
    unix = rules["local-system-paths"]
    assert unix["secretGroup"] == 1
    assert unix["regex"].startswith("/(")
    for rule in rules.values():
        assert rule["secretGroup"] == 1
        allow = rule["allowlists"][0]
        assert allow["regexTarget"] == "secret"
        assert all(pattern.startswith("^") and pattern.endswith("$") for pattern in allow["regexes"])
    scanner = shutil.which("gitleaks")
    if scanner is None:
        pytest.skip("gitleaks is checked in security CI")
    (tmp_path / "bad.txt").write_text("/Users/" + "YOU /Users/" + "YOUNG/project")
    result = subprocess.run([scanner, "dir", "--redact", "--no-banner", "--config",
                             str(ROOT / ".gitleaks.toml"), str(tmp_path)], capture_output=True)
    assert result.returncode == 1


@pytest.mark.parametrize("text,expected", [
    ("/home/" + "someone/project", 1),
    ("/Users/" + "someone/project", 1),
    ("C:" + "\\Users\\someone\\project", 1),
    ("C:" + "/Users/" + "someone/project", 1),
    ("/home/" + "user/project", 0),
    ("/Users/" + "YOU/project", 0),
    ("C:" + "\\Users\\YOU\\project", 0),
    ("/home/" + "userbob/project", 1),
    ("/Users/" + "YOUNG/project", 1),
    ("/home/" + "user /home/" + "someone/project", 1),
    ("prefix /home/" + "someone", 1),
])
def test_gitleaks_reports_real_local_paths_and_allows_placeholders(tmp_path, text, expected):
    scanner = shutil.which("gitleaks")
    if scanner is None:
        pytest.skip("gitleaks is checked in security CI")
    (tmp_path / "bad.txt").write_text(text + "\n", encoding="utf-8")
    result = subprocess.run([scanner, "dir", "--redact", "--no-banner", "--config",
                             str(ROOT / ".gitleaks.toml"), str(tmp_path)], capture_output=True)
    assert result.returncode == expected


def test_scanner_command_failure_is_not_clean(tmp_path, monkeypatch):
    target = tmp_path / "input"
    target.write_text("safe")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    fake = fakebin / "grep"
    fake.write_text("#!/bin/sh\nexit 2\n")
    fake.chmod(0o700)
    monkeypatch.setenv("PATH", str(fakebin) + os.pathsep + os.environ["PATH"])
    assert scan(target).returncode == 2


def test_merge_added_line_is_scanned(repo):
    script = setup_scripts(repo)
    _git(repo, "checkout", "-q", "main")
    (repo / "f.txt").write_text("main\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "main change")
    _git(repo, "checkout", "-q", "issue")
    (repo / "f.txt").write_text("issue\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "issue change")
    base = _git(repo, "rev-parse", "HEAD").strip()
    result = subprocess.run(["git", "merge", "--no-edit", "main"], cwd=repo, capture_output=True)
    assert result.returncode == 1
    (repo / "f.txt").write_text("++ /home/" + "someone/project\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "resolve")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    assert check_range(repo, script, base, tip).returncode != 0


def test_push_range_handles_crlf_without_bypass(repo):
    script = setup_scripts(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    fake_secret = "".join(("abc123", "456789XYZ"))
    (repo / "crlf.txt").write_bytes(f"token = {fake_secret}\r\n".encode("ascii"))
    _git(repo, "add", "crlf.txt")
    _git(repo, "commit", "-qm", "crlf change")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    result = check_range(repo, script, base, tip)
    assert result.returncode != 0


def test_push_range_requires_to_flag_when_args_supplied(repo):
    script = setup_scripts(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    result = subprocess.run(
        ["bash", str(script), "--from", head],
        cwd=repo,
        capture_output=True,
    )
    assert result.returncode == 2


def test_push_range_handles_sha256_zero_oids(repo):
    script = setup_scripts(repo)
    tip = commit_bad_ancestor(repo)
    zero64 = "0" * 64
    assert check_range(repo, script, tip, zero64).returncode == 0
    assert check_range(repo, script, zero64, tip).returncode != 0


def test_sensitive_text_scans_filename_with_equals(tmp_path):
    clean = tmp_path / "env=clean.txt"
    clean.write_text("safe text\n", encoding="utf-8")
    assert scan(clean).returncode == 0

    bad = tmp_path / "env=bad.txt"
    bad.write_text("/home/" + "someone/project\n", encoding="utf-8")
    result = scan(bad)
    assert result.returncode == 1
    assert "rule=local-path" in result.stderr.decode()


_B64 = "A1b2C3d4E5f6G7h8I9j0"
_PROVIDER_AND_PEM_MESSAGES = {
    "aws-sts": "ASIA" + "A1B2C3D4E5F6G7H8",
    "slack-token": "xoxb-" + _B64,
    "google": "AIza" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r",
    "gitlab": "glpat-" + _B64,
    "stripe-sk": "sk_" + "live_" + _B64 + "x",
    "stripe-rk": "rk_" + "live_" + _B64 + "x",
    "npm": "npm_" + _B64 + "K1l2M3n4O5p6Q7r8",
    "pypi": "pypi-" + "AgEIcHlwaS5vcmc" + _B64 * 3,
    "huggingface": "hf_" + _B64 + "K1l2M3n4O5",
    "slack-webhook": "https://hooks.slack.com/services/" + "T0123ABCD/B0123ABCD/" + _B64,
    "pem-rsa": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "pem-pgp": "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----",
    "pem-ssh2": "---- BEGIN SSH2 ENCRYPTED " + "PRIVATE KEY ----",
}


@pytest.mark.parametrize("kind", sorted(_PROVIDER_AND_PEM_MESSAGES))
def test_push_range_blocks_provider_tokens_and_pem_in_commit_messages(repo, kind):
    script = setup_scripts(repo)
    base = _git(repo, "rev-parse", "HEAD").strip()
    payload = _PROVIDER_AND_PEM_MESSAGES[kind]
    _git(repo, "commit", "--allow-empty", "-qm", f"notes: {payload}")
    tip = _git(repo, "rev-parse", "HEAD").strip()
    result = check_range(repo, script, base, tip)
    assert result.returncode != 0
    err = result.stderr.decode()
    assert "rule=known-token" in err
    assert payload not in err


def test_windows_and_macos_path_placeholders_aligned(tmp_path):
    target = tmp_path / "input.txt"
    target.write_text("C:" + "/Users/" + "USERNAME/project\n/Users/" + "USERNAME/project\n", encoding="utf-8")
    assert scan(target).returncode == 0
    scanner = shutil.which("gitleaks")
    if scanner is not None:
        result = subprocess.run(
            [scanner, "dir", "--redact", "--no-banner", "--config", str(ROOT / ".gitleaks.toml"), str(target)],
            capture_output=True,
        )
        assert result.returncode == 0


def test_security_policy_workflow_isolates_gitleaks_in_runner_temp():
    workflow = (ROOT / ".github/workflows/security-policy.yml").read_text(encoding="utf-8")
    assert 'mktemp -d "${RUNNER_TEMP}/gitleaks.XXXXXX"' in workflow
    assert 'tar -xzf "${work_dir}/${archive}" -C "${work_dir}"' in workflow
    assert workflow.count("trap 'rm ") >= 3
