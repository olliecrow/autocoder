from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from ._runner import CommandError, CommandTimeout, Runner, SubprocessRunner
from .codex import _read_timeout_s
from .config import load_config
from .git import GitClient
from .lock import inspect_session_lock
from .log import read_log_level
from .paths import (
    global_config_path,
    instance_id_path,
    issue_worktree_dir,
    managed_clone_dir,
    repo_config_path,
    repo_state_dir,
    worktrees_dir,
)
from .repo import RepoSpec, parse_repo_ssh_url, remote_matches_repo
from .security import redact_for_repo
from .state import load_repo_state


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str
    warning: bool = False


def _first_line(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return "no output"
    line = raw.splitlines()[0].strip()
    return line or "no output"


def _sanitize_doctor_text(text: str, *, managed_dir: Path | None = None) -> str:
    cleaned = (text or "").replace(str(Path.home()), "~")
    return redact_for_repo(cleaned, managed_dir=managed_dir)


def _run_command_check(
    *,
    runner: Runner,
    name: str,
    argv: list[str],
    timeout_s: float = 20.0,
    pass_detail: str = "ok",
    managed_dir: Path | None = None,
) -> CheckResult:
    try:
        res = runner.run(argv, check=False, timeout_s=timeout_s)
    except CommandTimeout:
        return CheckResult(
            name=name,
            ok=False,
            detail=_sanitize_doctor_text(f"timed out: {' '.join(argv)}", managed_dir=managed_dir),
        )
    except Exception as exc:
        return CheckResult(
            name=name,
            ok=False,
            detail=_sanitize_doctor_text(_first_line(str(exc)), managed_dir=managed_dir),
        )
    if res.returncode == 0:
        return CheckResult(name=name, ok=True, detail=pass_detail)
    raw_detail = _first_line(res.stderr) if (res.stderr or "").strip() else _first_line(res.stdout)
    return CheckResult(
        name=name,
        ok=False,
        detail=_sanitize_doctor_text(raw_detail, managed_dir=managed_dir),
    )


def _tool_check(tool: str) -> CheckResult:
    path = shutil.which(tool)
    if not path:
        return CheckResult(name=f"tool available: {tool}", ok=False, detail="not found on PATH")
    return CheckResult(name=f"tool available: {tool}", ok=True, detail=path)


def _check_instance_id_readonly(path: Path, *, managed_dir: Path | None = None) -> CheckResult:
    if path.is_symlink():
        return CheckResult("instance id", False, "instance id path is a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return CheckResult("instance id", True, "not created yet (will be created on first run)")
    except OSError as exc:
        return CheckResult(
            "instance id",
            False,
            _sanitize_doctor_text(f"unreadable: {_first_line(str(exc))}", managed_dir=managed_dir),
        )
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read().decode("utf-8", errors="replace").strip()
    except OSError as exc:
        return CheckResult(
            "instance id",
            False,
            _sanitize_doctor_text(f"unreadable: {_first_line(str(exc))}", managed_dir=managed_dir),
        )
    if not raw:
        return CheckResult("instance id", False, "instance id file is empty")
    return CheckResult("instance id", True, "present")


def _check_managed_clone_readonly(
    *,
    repo: RepoSpec,
    clone_dir: Path,
    runner: Runner,
) -> CheckResult:
    if not clone_dir.exists():
        return CheckResult("managed clone", True, "not cloned yet (will clone on run)")
    if not (clone_dir / ".git").exists():
        return CheckResult(
            "managed clone",
            False,
            _sanitize_doctor_text(f"directory exists without .git: {clone_dir}", managed_dir=clone_dir),
        )
    try:
        res = runner.run(
            ["git", "remote", "get-url", "--", "origin"],
            cwd=clone_dir,
            check=False,
            timeout_s=20.0,
        )
    except Exception as exc:
        return CheckResult(
            "managed clone",
            False,
            _sanitize_doctor_text(_first_line(str(exc)), managed_dir=clone_dir),
        )
    if res.returncode != 0:
        raw_detail = _first_line(res.stderr) if (res.stderr or "").strip() else _first_line(res.stdout)
        return CheckResult(
            "managed clone",
            False,
            _sanitize_doctor_text(f"unable to read origin remote: {raw_detail}", managed_dir=clone_dir),
        )
    remote_url = res.stdout.strip()
    if not remote_matches_repo(repo, remote_url):
        return CheckResult(
            "managed clone",
            False,
            _sanitize_doctor_text(
                f"origin remote mismatch (expected {repo.full_name}, got {remote_url or 'empty'})",
                managed_dir=clone_dir,
            ),
        )
    return CheckResult("managed clone", True, _sanitize_doctor_text(f"origin matches {repo.full_name}", managed_dir=clone_dir))


def _check_repository_settings(
    *,
    repo: RepoSpec,
    runner: Runner,
    managed_dir: Path | None = None,
) -> CheckResult:
    try:
        result = runner.run(
            ["gh", "repo", "view", repo.full_name, "--json", "hasIssuesEnabled,viewerPermission"],
            check=False,
            timeout_s=20.0,
        )
    except Exception as exc:
        return CheckResult(
            "repository settings",
            False,
            _sanitize_doctor_text(_first_line(str(exc)), managed_dir=managed_dir),
        )
    if result.returncode != 0:
        raw_detail = _first_line(result.stderr) if (result.stderr or "").strip() else _first_line(result.stdout)
        return CheckResult(
            "repository settings",
            False,
            _sanitize_doctor_text(raw_detail, managed_dir=managed_dir),
        )
    try:
        settings = json.loads(result.stdout)
    except Exception:
        return CheckResult("repository settings", False, "unable to parse repository settings JSON")
    if not isinstance(settings, dict):
        return CheckResult("repository settings", False, "unexpected repository settings payload")

    has_issues = settings.get("hasIssuesEnabled") is True
    perm = settings.get("viewerPermission")
    has_write = perm in {"WRITE", "MAINTAIN", "ADMIN"}
    if has_issues and has_write:
        return CheckResult("repository settings", True, f"issues enabled and write permission ({perm})")
    if not has_issues and not has_write:
        return CheckResult(
            "repository settings",
            False,
            f"GitHub Issues disabled (hasIssuesEnabled={settings.get('hasIssuesEnabled')!r}) "
            f"and insufficient viewerPermission ({perm!r}; need WRITE, MAINTAIN, or ADMIN)",
        )
    if not has_issues:
        return CheckResult(
            "repository settings",
            False,
            f"GitHub Issues disabled on repository (hasIssuesEnabled={settings.get('hasIssuesEnabled')!r})",
        )
    return CheckResult(
        "repository settings",
        False,
        f"insufficient repository permission (viewerPermission={perm!r}; need WRITE, MAINTAIN, or ADMIN)",
    )


def _doctor_checks(*, repo: RepoSpec, runner: Runner) -> list[CheckResult]:
    checks: list[CheckResult] = []
    clone_dir = managed_clone_dir(repo)

    checks.append(_tool_check("git"))
    checks.append(_tool_check("gh"))
    checks.append(_tool_check("codex"))

    try:
        cfg = load_config(global_path=global_config_path(), repo_path=repo_config_path(repo))
        ok = bool(cfg.allowed_github_logins)
        detail = f"allowed logins: {', '.join(cfg.allowed_github_logins)}; mentions: {', '.join(cfg.mentions)}"
        checks.append(CheckResult("config", ok, detail if ok else "set allowed_github_logins in config"))
        is_danger = cfg.codex_sandbox == "danger-full-access"
        checks.append(
            CheckResult(
                "codex sandbox",
                True,
                "danger-full-access (full host filesystem and network access)" if is_danger else cfg.codex_sandbox,
                warning=is_danger,
            )
        )
    except (ValueError, OSError) as exc:
        checks.append(
            CheckResult(
                "config",
                False,
                _sanitize_doctor_text(_first_line(str(exc)), managed_dir=clone_dir),
            )
        )

    try:
        timeout_s = _read_timeout_s()
        checks.append(CheckResult("codex timeout", True, f"{timeout_s}s"))
    except ValueError as exc:
        checks.append(
            CheckResult(
                "codex timeout",
                False,
                _sanitize_doctor_text(_first_line(str(exc)), managed_dir=clone_dir),
            )
        )

    try:
        log_level = read_log_level()
        checks.append(CheckResult("log level", True, log_level))
    except ValueError as exc:
        checks.append(
            CheckResult(
                "log level",
                False,
                _sanitize_doctor_text(_first_line(str(exc)), managed_dir=clone_dir),
            )
        )

    state_path = repo_state_dir(repo) / "state.json"
    if not state_path.exists():
        checks.append(CheckResult("state file", True, "not created yet"))
    else:
        try:
            state = load_repo_state(state_path)
            checks.append(CheckResult("state file", True, f"valid ({len(state.issues)} owned issue(s))"))
        except (ValueError, OSError) as exc:
            checks.append(
                CheckResult(
                    "state file",
                    False,
                    _sanitize_doctor_text(_first_line(str(exc)), managed_dir=clone_dir),
                )
            )

    checks.append(_check_instance_id_readonly(instance_id_path(), managed_dir=clone_dir))
    checks.append(_check_managed_clone_readonly(repo=repo, clone_dir=clone_dir, runner=runner))

    try:
        auth = runner.run(["gh", "auth", "status"], check=False, timeout_s=20.0)
        checks.append(
            CheckResult(
                "gh auth status",
                auth.returncode == 0,
                "authenticated" if auth.returncode == 0 else "authentication check failed",
            )
        )
        scopes = re.findall(r"Token scopes:\s*([^\n]+)", auth.stdout + auth.stderr)
        broad = any(
            scope in {"repo", "workflow", "admin:org", "delete_repo"}
            for line in scopes
            for scope in re.findall(r"[a-zA-Z_:]+", line)
        )
        checks.append(
            CheckResult(
                "token scopes",
                True,
                "broad scopes; use a single-repo token (README Recommended isolation)"
                if broad
                else "fine-grained or not reported",
                warning=broad,
            )
        )
    except Exception:
        checks.append(CheckResult("gh auth status", False, "authentication check failed"))

    checks.append(_check_repository_settings(repo=repo, runner=runner, managed_dir=clone_dir))

    has_git_clone = (clone_dir / ".git").exists()
    for key in ("user.name", "user.email"):
        try:
            args = ["git", "config", "--get", key] if has_git_clone else ["git", "config", "--global", "--get", key]
            result = runner.run(args, cwd=clone_dir if has_git_clone else None, check=False, timeout_s=20.0)
            ok = result.returncode == 0 and bool(result.stdout.strip())
            checks.append(CheckResult(f"git identity: {key}", ok, "configured" if ok else "not configured"))
        except Exception:
            checks.append(CheckResult(f"git identity: {key}", False, "unable to check"))

    checks.append(
        _run_command_check(
            runner=runner,
            name="codex login status",
            argv=["codex", "login", "status"],
            pass_detail="authenticated",
            managed_dir=clone_dir,
        )
    )
    checks.append(
        _run_command_check(
            runner=runner,
            name="remote repository reachable",
            argv=["git", "ls-remote", "--heads", "--", repo.ssh_url],
            timeout_s=30.0,
            pass_detail=repo.ssh_url,
            managed_dir=clone_dir,
        )
    )
    return checks


def run_doctor(
    *,
    repo_ssh_url: str,
    runner: Runner | None = None,
    json_output: bool = False,
    out: TextIO = sys.stdout,
) -> int:
    try:
        repo = parse_repo_ssh_url(repo_ssh_url)
    except ValueError as exc:
        msg = _sanitize_doctor_text(str(exc))
        if json_output:
            print(json.dumps({"ok": False, "error": msg}, indent=2, sort_keys=True), file=out)
        else:
            print(f"autocoder doctor error: {msg}", file=out)
        return 2

    rt = runner or SubprocessRunner()
    clone_dir = managed_clone_dir(repo)
    checks = _doctor_checks(repo=repo, runner=rt)
    all_ok = all(check.ok for check in checks)

    if json_output:
        payload = {
            "ok": all_ok,
            "result": "PASS" if all_ok else "FAIL",
            "repo": repo.full_name,
            "repo_ssh_url": repo.ssh_url,
            "checks": [
                {
                    "name": check.name,
                    "ok": check.ok,
                    "warning": check.warning,
                    "status": "warn" if check.warning else "ok" if check.ok else "fail",
                    "detail": _sanitize_doctor_text(check.detail, managed_dir=clone_dir),
                }
                for check in checks
            ],
        }
        print(json.dumps(payload, indent=2, sort_keys=True), file=out)
        return 0 if all_ok else 1

    print("autocoder doctor", file=out)
    print(f"repo: {repo.full_name}", file=out)
    print(f"repo ssh url: {repo.ssh_url}", file=out)
    print(file=out)

    for check in checks:
        state = "warn" if check.warning else "ok" if check.ok else "fail"
        detail = _sanitize_doctor_text(check.detail, managed_dir=clone_dir)
        print(f"[{state}] {check.name} - {detail}", file=out)

    if all_ok:
        print("\ndoctor result: PASS", file=out)
        return 0
    print("\ndoctor result: FAIL", file=out)
    return 1


def run_dry_run(
    *,
    repo_ssh_url: str,
    json_output: bool = False,
    out: TextIO = sys.stdout,
) -> int:
    managed_dir: Path | None = None
    try:
        repo = parse_repo_ssh_url(repo_ssh_url)
        managed_dir = managed_clone_dir(repo)
        global_cfg = global_config_path()
        repo_cfg = repo_config_path(repo)
        cfg = load_config(global_path=global_cfg, repo_path=repo_cfg)
        if not cfg.allowed_github_logins:
            raise ValueError(
                'no allowed_github_logins configured; add allowed_github_logins = ["<login>"] to ~/autocoder/config.toml'
            )
        timeout_s = _read_timeout_s()
        log_level = read_log_level()
        state_dir = repo_state_dir(repo)
        state_path = state_dir / "state.json"
        lock_path = state_dir / "session.lock"
        state = load_repo_state(state_path)
    except (ValueError, OSError) as exc:
        msg = _sanitize_doctor_text(str(exc), managed_dir=managed_dir)
        if json_output:
            print(json.dumps({"ok": False, "error": msg}, indent=2, sort_keys=True), file=out)
        else:
            print(f"autocoder dry-run error: {msg}", file=out)
        return 2

    clone_exists = (managed_dir / ".git").exists()
    state_exists = state_path.exists()
    owned_issues = [
        {
            "issue": issue_number,
            "branch": issue_state.branch,
            "pr": issue_state.pr,
            "run_failed": issue_state.run_failed,
        }
        for issue_number, issue_state in sorted(state.issues.items())
    ]
    planned_order = [
        "parse repo and load global plus repo config",
        "acquire per-repo session lock",
        "ensure managed clone is present and synced",
        "discover default branch and ensure required labels",
        "load repo state and start polling loop",
        "each loop scans open opted-in issues and processes one issue worktree at a time",
        "codex results are applied, branch updates are pushed, and PR status is updated",
        "state is persisted and loop sleeps before next poll",
        "loop exits only on interrupt",
    ]

    sanitized_paths = {
        "global_config": _sanitize_doctor_text(str(global_cfg), managed_dir=managed_dir),
        "repo_config": _sanitize_doctor_text(str(repo_cfg), managed_dir=managed_dir),
        "managed_clone": _sanitize_doctor_text(str(managed_dir), managed_dir=managed_dir),
        "state_file": _sanitize_doctor_text(str(state_path), managed_dir=managed_dir),
        "lock_file": _sanitize_doctor_text(str(lock_path), managed_dir=managed_dir),
    }

    if json_output:
        payload = {
            "ok": True,
            "repo": repo.full_name,
            "repo_ssh_url": repo.ssh_url,
            "config": {
                "allowed_github_logins": list(cfg.allowed_github_logins),
                "mentions": list(cfg.mentions),
                "codex_sandbox": cfg.codex_sandbox,
                "codex_timeout_s": timeout_s,
                "log_level": log_level,
            },
            "paths": sanitized_paths,
            "managed_clone_exists": clone_exists,
            "state_exists": state_exists,
            "owned_issues": owned_issues,
            "planned_order": planned_order,
        }
        print(json.dumps(payload, indent=2, sort_keys=True), file=out)
        return 0

    print("autocoder dry-run", file=out)
    print(f"repo: {repo.full_name}", file=out)
    print(f"repo ssh url: {repo.ssh_url}", file=out)
    print(f"managed clone path: {sanitized_paths['managed_clone']} ({'present' if clone_exists else 'missing'})", file=out)
    print(f"state path: {sanitized_paths['state_file']} ({'present' if state_exists else 'missing'})", file=out)
    print(f"lock path: {sanitized_paths['lock_file']}", file=out)
    print(file=out)

    print("effective config:", file=out)
    print(f"- allowed_github_logins: {', '.join(cfg.allowed_github_logins)}", file=out)
    print(f"- mentions: {', '.join(cfg.mentions) if cfg.mentions else '(none)'}", file=out)
    print(f"- codex_sandbox: {cfg.codex_sandbox}", file=out)
    print(f"- codex_timeout_s: {timeout_s}", file=out)
    print(f"- log_level: {log_level}", file=out)
    print(file=out)

    print(f"owned issues ({len(owned_issues)}):", file=out)
    if owned_issues:
        for item in owned_issues:
            pr_text = f"#{item['pr']}" if item["pr"] is not None else "(none)"
            print(
                f"- #{item['issue']}: branch={item['branch'] or '(none)'} pr={pr_text} run_failed={item['run_failed']}",
                file=out,
            )
    else:
        print("- (none)", file=out)
    print(file=out)

    print("planned order:", file=out)
    for idx, step in enumerate(planned_order, start=1):
        print(f"{idx}. {step}", file=out)
        if idx == 1:
            print(f"   - global config: {sanitized_paths['global_config']}", file=out)
            print(f"   - repo config: {sanitized_paths['repo_config']}", file=out)
    print(file=out)
    print("dry-run only: no clone, no codex execution, no commit, no push, and no PR update was performed.", file=out)
    return 0


_ORPHAN_WORKTREE_RE = re.compile(r"^issue-([1-9][0-9]*)$")


def run_status(
    *,
    repo_ssh_url: str,
    runner: Runner | None = None,
    json_output: bool = False,
    out: TextIO = sys.stdout,
) -> int:
    managed_dir: Path | None = None
    try:
        repo = parse_repo_ssh_url(repo_ssh_url)
        managed_dir = managed_clone_dir(repo)
        state_dir = repo_state_dir(repo)
        state_path = state_dir / "state.json"
        lock_path = state_dir / "session.lock"
        state = load_repo_state(state_path)
        lock_status = inspect_session_lock(path=lock_path)
    except (ValueError, OSError) as exc:
        msg = _sanitize_doctor_text(str(exc), managed_dir=managed_dir)
        if json_output:
            print(json.dumps({"ok": False, "error": msg}, indent=2, sort_keys=True), file=out)
        else:
            print(f"autocoder status error: {msg}", file=out)
        return 2

    rt = runner or SubprocessRunner()
    git = GitClient(runner=rt)
    clone_exists = (managed_dir / ".git").exists()

    owned_issues: list[dict[str, object]] = []
    for issue_number, issue_state in sorted(state.issues.items()):
        wt_dir = issue_worktree_dir(repo, issue_number)
        wt_exists = wt_dir.is_dir() and not wt_dir.is_symlink()
        dirty: bool | None = None
        in_progress_git_op: bool | None = None
        if wt_exists:
            try:
                dirty = bool(git.status_porcelain(cwd=wt_dir, no_optional_locks=True).strip())
                in_progress_git_op = git.has_in_progress_operation(cwd=wt_dir)
            except (CommandError, CommandTimeout, OSError):
                dirty = None
                in_progress_git_op = None

        codex_log: dict[str, object] = {
            "exists": False,
            "size_bytes": None,
            "mtime_epoch": None,
            "mtime_utc": None,
        }
        if wt_exists:
            log_path = wt_dir / ".autocoder" / "plan" / "codex-run.log"
            if log_path.is_file() and not log_path.is_symlink():
                try:
                    st = log_path.stat()
                    codex_log = {
                        "exists": True,
                        "size_bytes": st.st_size,
                        "mtime_epoch": int(st.st_mtime),
                        "mtime_utc": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(timespec="seconds"),
                    }
                except OSError:
                    pass

        owned_issues.append(
            {
                "issue": issue_number,
                "branch": issue_state.branch,
                "pr": issue_state.pr,
                "run_failed": issue_state.run_failed,
                "local_changes_after_run": issue_state.local_changes_after_run,
                "last_notice": issue_state.last_notice,
                "merge_conflict_count": len(issue_state.merge_conflict_paths),
                "worktree_exists": wt_exists,
                "dirty": dirty,
                "in_progress_git_op": in_progress_git_op,
                "codex_log": codex_log,
            }
        )

    orphaned_worktrees: list[str] = []
    wt_root = worktrees_dir(repo)
    if wt_root.is_dir() and not wt_root.is_symlink():
        for entry in sorted(wt_root.iterdir(), key=lambda p: p.name):
            match = _ORPHAN_WORKTREE_RE.fullmatch(entry.name)
            if not match:
                continue
            issue_num = int(match.group(1))
            if issue_num not in state.issues:
                orphaned_worktrees.append(entry.name)

    lock_payload = {
        "exists": lock_status.exists,
        "active": lock_status.active,
        "pid": lock_status.pid,
        "instance_id": lock_status.instance_id,
        "created_at_epoch": lock_status.created_at_epoch,
        "repo": lock_status.repo,
    }

    if json_output:
        payload = {
            "ok": True,
            "repo": repo.full_name,
            "repo_ssh_url": repo.ssh_url,
            "session_lock": lock_payload,
            "managed_clone_exists": clone_exists,
            "owned_issues": owned_issues,
            "orphaned_worktrees": orphaned_worktrees,
        }
        print(json.dumps(payload, indent=2, sort_keys=True), file=out)
        return 0

    print("autocoder status", file=out)
    print(f"repo: {repo.full_name}", file=out)
    print(f"repo ssh url: {repo.ssh_url}", file=out)
    if lock_status.active:
        lock_desc = f"active (pid={lock_status.pid})" if lock_status.pid is not None else "active"
    elif lock_status.exists:
        lock_desc = "inactive (stale lock file)"
    else:
        lock_desc = "inactive"
    print(f"session lock: {lock_desc}", file=out)
    print(f"managed clone: {'present' if clone_exists else 'missing'}", file=out)
    print(file=out)

    print(f"owned issues ({len(owned_issues)}):", file=out)
    if owned_issues:
        for item in owned_issues:
            pr_text = f"#{item['pr']}" if item["pr"] is not None else "(none)"
            log_info = item["codex_log"]
            assert isinstance(log_info, dict)
            log_text = (
                f"{log_info['size_bytes']}B @ {log_info['mtime_utc']}"
                if log_info["exists"]
                else "missing"
            )
            print(
                f"- #{item['issue']}: branch={item['branch'] or '(none)'} pr={pr_text} "
                f"run_failed={item['run_failed']} local_changes_after_run={item['local_changes_after_run']} "
                f"last_notice={item['last_notice'] or '(none)'} merge_conflicts={item['merge_conflict_count']} "
                f"worktree={'present' if item['worktree_exists'] else 'missing'} "
                f"dirty={item['dirty']} in_progress_git_op={item['in_progress_git_op']} "
                f"codex_log={log_text}",
                file=out,
            )
    else:
        print("- (none)", file=out)

    print(file=out)
    print(f"orphaned worktrees ({len(orphaned_worktrees)}):", file=out)
    if orphaned_worktrees:
        for name in orphaned_worktrees:
            print(f"- {name}", file=out)
    else:
        print("- (none)", file=out)
    return 0


__all__ = ["run_doctor", "run_dry_run", "run_status", "CheckResult"]
