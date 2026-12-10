from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._runner import Runner
from .state import write_text_atomic

_CODEX_MODEL = "gpt-5.6-sol"
_CODEX_REASONING_EFFORT = "high"
_CODEX_SANDBOX = "workspace-write"
_CODEX_APPROVAL_POLICY = "never"


def _read_timeout_s() -> int:
    raw = (os.environ.get("AUTOCODER_CODEX_TIMEOUT_S") or "").strip()
    if not raw:
        return 36000
    try:
        v = int(raw)
    except ValueError as exc:
        raise ValueError("AUTOCODER_CODEX_TIMEOUT_S must be an integer number of seconds") from exc
    if v <= 0:
        raise ValueError("AUTOCODER_CODEX_TIMEOUT_S must be greater than zero")
    return v




@dataclass(frozen=True)
class CodexOutput:
    decision: str
    issue_comment_markdown: str | None
    pr_comment_markdown: str | None
    pr_title: str | None
    pr_body_markdown: str | None
    commit_message: str | None
    tests_ran: tuple[str, ...]


_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "decision": {
            "type": "string",
            "enum": ["needs_info", "ready", "no_action"],
        },
        "issue_comment_markdown": {"type": ["string", "null"]},
        "pr_comment_markdown": {"type": ["string", "null"]},
        "pr_title": {"type": ["string", "null"]},
        "pr_body_markdown": {"type": ["string", "null"]},
        "commit_message": {"type": ["string", "null"]},
        "tests_ran": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "decision",
        "issue_comment_markdown",
        "pr_comment_markdown",
        "pr_title",
        "pr_body_markdown",
        "commit_message",
        "tests_ran",
    ],
}


class CodexClient:
    def __init__(self, *, runner: Runner, sandbox: str = _CODEX_SANDBOX):
        self._sandbox = sandbox
        self._runner = runner
        self._timeout_s = _read_timeout_s()

    def run_exec(
        self,
        *,
        workdir: Path,
        prompt: str,
        schema_path: Path,
        output_path: Path,
    ) -> CodexOutput:
        schema_path.parent.mkdir(parents=True, exist_ok=True)
        if schema_path.is_symlink():
            raise RuntimeError("refusing to use symlinked schema path")
        write_text_atomic(
            schema_path,
            json.dumps(_OUTPUT_SCHEMA, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.unlink(missing_ok=True)

        # Use stdin for the prompt to avoid shell quoting issues.
        self._runner.run(
            [
                "codex",
                "-a",
                _CODEX_APPROVAL_POLICY,
                "-m",
                _CODEX_MODEL,
                "-c",
                f'model_reasoning_effort="{_CODEX_REASONING_EFFORT}"',
                "exec",
                "-s",
                self._sandbox,
                "-C",
                str(workdir),
                "--output-schema",
                str(schema_path),
                "--output-last-message",
                str(output_path),
                "-",
            ],
            input_text=prompt,
            timeout_s=float(self._timeout_s),
            check=True,
            log_path=schema_path.parent / "codex-run.log",
        )

        raw = output_path.read_text(encoding="utf-8").strip()
        data = json.loads(raw)
        return CodexOutput(
            decision=data["decision"],
            issue_comment_markdown=data["issue_comment_markdown"],
            pr_comment_markdown=data["pr_comment_markdown"],
            pr_title=data["pr_title"],
            pr_body_markdown=data["pr_body_markdown"],
            commit_message=data["commit_message"],
            tests_ran=tuple(data.get("tests_ran") or []),
        )
