from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class IssueState:
    branch: str | None = None
    pr: int | None = None
    last_notice: str | None = None
    pr_search_done: bool = False
    run_failed: bool = False
    # A completed run left these local changes; do not start recovery runs for them again.
    local_changes_after_run: bool = False
    trusted_issue_body: str | None = None
    last_seen_issue_updated_at: str | None = None
    last_seen_pr_updated_at: str | None = None
    last_seen_default_branch_sha: str | None = None
    # Digests of allowlisted human activity (used to ignore noise from other users).
    last_seen_allowed_issue_digest: str | None = None
    last_seen_allowed_pr_digest: str | None = None
    # Conflict paths captured before the worker runs, so a later retry still checks them.
    merge_conflict_paths: tuple[str, ...] = ()
    # Non-conflict paths already staged at that same moment (clean merge results).
    merge_staged_paths: tuple[str, ...] = ()


@dataclass
class RepoState:
    """
    Per-repo persistent state.

    `issues` contains per-issue cursors/digests for issues currently owned by this autocoder instance.
    """

    issues: dict[int, IssueState] = field(default_factory=dict)


def _optional_string(value: object, *, field_name: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ValueError(f"invalid state field {field_name}: expected a string or null")


def _optional_integer(value: object, *, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid state field {field_name}: expected an integer or null")
    return value


def _path_tuple(value: object, *, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"invalid state field {field_name}: expected a list")
    paths: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or "\n" in item or "\0" in item:
            raise ValueError(f"invalid state field {field_name}: expected paths")
        paths.append(item)
    return tuple(paths)


def _boolean(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"invalid state field {field_name}: expected a boolean")
    return value


def _issue_state_from_mapping(data: dict[str, object], *, field_prefix: str) -> IssueState:
    return IssueState(
        last_notice=_optional_string(data.get("last_notice"), field_name="last_notice"),
        pr_search_done=_boolean(data.get("pr_search_done", False), field_name="pr_search_done"),
        run_failed=_boolean(data.get("run_failed", False), field_name="run_failed"),
        local_changes_after_run=_boolean(data.get("local_changes_after_run", False),
                                         field_name="local_changes_after_run"),
        branch=_optional_string(data.get("branch"), field_name=f"{field_prefix}.branch"),
        pr=_optional_integer(data.get("pr"), field_name=f"{field_prefix}.pr"),
        trusted_issue_body=_optional_string(
            data.get("trusted_issue_body"),
            field_name=f"{field_prefix}.trusted_issue_body",
        ),
        last_seen_issue_updated_at=_optional_string(
            data.get("last_seen_issue_updated_at"),
            field_name=f"{field_prefix}.last_seen_issue_updated_at",
        ),
        last_seen_pr_updated_at=_optional_string(
            data.get("last_seen_pr_updated_at"),
            field_name=f"{field_prefix}.last_seen_pr_updated_at",
        ),
        last_seen_default_branch_sha=_optional_string(
            data.get("last_seen_default_branch_sha"),
            field_name=f"{field_prefix}.last_seen_default_branch_sha",
        ),
        last_seen_allowed_issue_digest=_optional_string(
            data.get("last_seen_allowed_issue_digest"),
            field_name=f"{field_prefix}.last_seen_allowed_issue_digest",
        ),
        last_seen_allowed_pr_digest=_optional_string(
            data.get("last_seen_allowed_pr_digest"),
            field_name=f"{field_prefix}.last_seen_allowed_pr_digest",
        ),
        merge_conflict_paths=_path_tuple(
            data.get("merge_conflict_paths"),
            field_name=f"{field_prefix}.merge_conflict_paths",
        ),
        merge_staged_paths=_path_tuple(
            data.get("merge_staged_paths"),
            field_name=f"{field_prefix}.merge_staged_paths",
        ),
    )


def load_repo_state(path: Path) -> RepoState:
    if not path.exists():
        return RepoState()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid state: expected a JSON object")

    if "issues" not in data:
        raise ValueError("unsupported state schema; remove the state file to start fresh")

    raw_issues = data.get("issues")
    if not isinstance(raw_issues, dict):
        raise ValueError("invalid state field issues: expected an object")

    issues: dict[int, IssueState] = {}
    for key, value in raw_issues.items():
        try:
            issue_number = int(key)
        except (TypeError, ValueError):
            raise ValueError(f"invalid state issue key {key!r}: expected an integer") from None
        if issue_number <= 0:
            raise ValueError(f"invalid state issue key {key!r}: expected a positive integer")
        if not isinstance(value, dict):
            raise ValueError(f"invalid state field issues.{key}: expected an object")
        issues[issue_number] = _issue_state_from_mapping(
            value,
            field_prefix=f"issues.{key}",
        )

    return RepoState(issues=issues)


def write_text_atomic(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            os.fchmod(temp_file.fileno(), mode)
            temp_file.write(text)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        temp_path.replace(path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def save_repo_state(path: Path, state: RepoState) -> None:
    data = {
        "issues": {str(k): asdict(v) for k, v in sorted(state.issues.items(), key=lambda it: it[0])},
    }
    serialized = json.dumps(data, indent=2, sort_keys=True) + "\n"
    write_text_atomic(path, serialized, mode=0o600)
