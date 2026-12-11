from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ._runner import CmdResult, CommandError, CommandTimeout, Runner, _stop_process_group

_MAX_BLOB_BYTES = 100 * 1024 * 1024  # GitHub rejects larger files.
_DEFAULT_MARKER_WIDTH = 7
_LOCAL_GIT_TIMEOUT_S = 120.0
_NETWORK_GIT_TIMEOUT_S = 300.0
_CLONE_TIMEOUT_S = 600.0
_SCAN_CHUNK_BYTES = 256 * 1024
_SCAN_OVERLAP_BYTES = 4096


def _marker_pattern(minimum: int) -> re.Pattern[bytes]:
    # Git writes exactly conflict-marker-size characters (default 7). Honor a
    # shorter configured size. Any longer run still matches, so a wide marker
    # cannot hide. diff3 and zdiff3 add a ||||||| base section of the same width.
    # A line of only "=" is a heading underline, not a marker.
    least = minimum if minimum > 0 else _DEFAULT_MARKER_WIDTH
    text = rf"^(?:<{{{least},}}|>{{{least},}}|\|{{{least},}})(?: |$)"
    return re.compile(text.encode("ascii"))


def _has_conflict_markers(path: Path, *, minimum: int = _DEFAULT_MARKER_WIDTH) -> bool:
    # A deleted file or a symlink has no marker text to check.
    if path.is_symlink() or not path.is_file():
        return False
    pattern = _marker_pattern(minimum)
    with path.open("rb") as f:
        for line in f:
            if pattern.match(line.rstrip(b"\r\n")) is not None:
                return True
    return False


def _decode_utf8_chunk(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        # A chunk boundary inside a valid UTF-8 file can split at most 3 bytes at either end.
        start = 0
        while start < min(3, len(data)) and (data[start] & 0xC0) == 0x80:
            start += 1
        end = len(data)
        for trim in range(4):
            if end - trim <= start:
                return None
            try:
                return data[start : end - trim].decode("utf-8")
            except UnicodeDecodeError:
                continue
        return None


def _read_exact(stream, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise RuntimeError("unexpected EOF while reading git cat-file --batch output")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class GitWorktree:
    path: Path
    branch: str


class GitClient:
    def __init__(self, *, runner: Runner):
        self._runner = runner

    def _git(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        check: bool = True,
        timeout_s: float = _LOCAL_GIT_TIMEOUT_S,
    ) -> str:
        res = self._runner.run(["git", *args], cwd=cwd, check=check, timeout_s=timeout_s)
        return res.stdout

    def is_git_repo(self, path: Path) -> bool:
        return (path / ".git").exists()

    def clone(self, *, repo_url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._runner.run(
            ["git", "clone", "--", repo_url, str(dest)],
            check=True,
            timeout_s=_CLONE_TIMEOUT_S,
        )

    def fetch(self, *, cwd: Path) -> None:
        self._git(["fetch", "--prune", "origin"], cwd=cwd, timeout_s=_NETWORK_GIT_TIMEOUT_S)

    def origin_head_branch(self, *, cwd: Path) -> str:
        branch = self._git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=cwd).strip()
        if branch.startswith("origin/") and branch.removeprefix("origin/"):
            return branch.removeprefix("origin/")
        return ""

    def remote_get_url(self, *, cwd: Path, name: str) -> str:
        out = self._git(["remote", "get-url", "--", name], cwd=cwd)
        return out.strip()

    def rev_parse(self, *, cwd: Path, rev: str) -> str:
        return self._git(["rev-parse", "--verify", "--end-of-options", rev], cwd=cwd).strip()

    def branch_exists(self, *, cwd: Path, branch: str) -> bool:
        res = self._runner.run(
            ["git", "show-ref", "--verify", "--quiet", "--", f"refs/heads/{branch}"],
            cwd=cwd,
            check=False,
            timeout_s=_LOCAL_GIT_TIMEOUT_S,
        )
        return res.returncode == 0

    def remote_branch_exists(self, *, cwd: Path, remote: str, branch: str) -> bool:
        res = self._runner.run(
            ["git", "show-ref", "--verify", "--quiet", "--", f"refs/remotes/{remote}/{branch}"],
            cwd=cwd,
            check=False,
            timeout_s=_LOCAL_GIT_TIMEOUT_S,
        )
        return res.returncode == 0

    def worktree_add(
        self,
        *,
        repo_dir: Path,
        worktree_path: Path,
        branch: str,
        base_ref: str,
    ) -> GitWorktree:
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        # Clear stale worktree registrations if a previous worktree directory vanished.
        self.worktree_prune(repo_dir=repo_dir)
        if self.branch_exists(cwd=repo_dir, branch=branch):
            self._git(["worktree", "add", "--", str(worktree_path), branch], cwd=repo_dir)
        else:
            # If a remote branch already exists (resume case), base the new local branch on it.
            start_ref = base_ref
            if self.remote_branch_exists(cwd=repo_dir, remote="origin", branch=branch):
                start_ref = f"origin/{branch}"
            self._git(["worktree", "add", "-b", branch, "--", str(worktree_path), start_ref], cwd=repo_dir)
        return GitWorktree(path=worktree_path, branch=branch)

    def worktree_remove(self, *, repo_dir: Path, worktree_path: Path) -> None:
        # `git worktree remove` expects the path to be registered.
        self._git(["worktree", "remove", "--force", "--", str(worktree_path)], cwd=repo_dir)

    def worktree_prune(self, *, repo_dir: Path) -> None:
        self._git(["worktree", "prune"], cwd=repo_dir)

    def delete_local_branch(self, *, cwd: Path, branch: str) -> None:
        self._git(["branch", "-D", "--", branch], cwd=cwd)

    def delete_remote_branch(self, *, cwd: Path, branch: str) -> None:
        self._git(["push", "--delete", "--", "origin", branch], cwd=cwd, timeout_s=_NETWORK_GIT_TIMEOUT_S)

    def current_branch(self, *, cwd: Path) -> str:
        return self._git(["branch", "--show-current"], cwd=cwd).strip()

    def status_porcelain(self, *, cwd: Path, no_optional_locks: bool = False) -> str:
        args = ["--no-optional-locks", "status", "--porcelain"] if no_optional_locks else ["status", "--porcelain"]
        return self._git(args, cwd=cwd)

    def has_in_progress_operation(self, *, cwd: Path) -> bool:
        """
        Return True when a merge/rebase/cherry-pick/revert is in progress.
        """
        for ref in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD"):
            res = self._runner.run(
                ["git", "rev-parse", "-q", "--verify", "--end-of-options", ref],
                cwd=cwd,
                check=False,
                timeout_s=_LOCAL_GIT_TIMEOUT_S,
            )
            if res.returncode == 0:
                return True

        git_dir = self._git(["rev-parse", "--git-dir"], cwd=cwd).strip()
        git_path = Path(git_dir)
        if not git_path.is_absolute():
            git_path = cwd / git_path

        return (git_path / "rebase-apply").exists() or (git_path / "rebase-merge").exists()

    def merge(self, *, cwd: Path, ref: str) -> bool:
        """
        Merge `ref` into the current branch without rewriting history.

        Return False when the merge stopped on conflicts (left in place for resolution).
        """
        res = self._runner.run(
            ["git", "merge", "--no-edit", "--", ref],
            cwd=cwd,
            check=False,
            timeout_s=_LOCAL_GIT_TIMEOUT_S,
        )
        if res.returncode == 0:
            return True
        if self.merge_in_progress(cwd=cwd):
            return False
        raise CommandError(result=res)

    def merge_in_progress(self, *, cwd: Path) -> bool:
        res = self._runner.run(
            ["git", "rev-parse", "-q", "--verify", "--end-of-options", "MERGE_HEAD"],
            cwd=cwd,
            check=False,
            timeout_s=_LOCAL_GIT_TIMEOUT_S,
        )
        return res.returncode == 0

    def unmerged_paths(self, *, cwd: Path) -> list[str]:
        out = self._git(["diff", "--name-only", "-z", "--diff-filter=U"], cwd=cwd)
        return sorted({p for p in out.split("\0") if p})

    def _marker_minimums(self, *, cwd: Path, rels: Sequence[str]) -> dict[str, int]:
        if not rels:
            return {}
        out = self._git(["check-attr", "-z", "conflict-marker-size", "--", *rels], cwd=cwd)
        parts = out.split("\0")
        result: dict[str, int] = {}
        for i in range(0, len(parts) - 2, 3):
            path_str = parts[i]
            raw = parts[i + 2]
            width = int(raw) if raw.isdigit() else _DEFAULT_MARKER_WIDTH
            if width < 1:
                width = _DEFAULT_MARKER_WIDTH
            # A configured width of 10 still matches; a width below 7 must match too.
            result[path_str] = min(width, _DEFAULT_MARKER_WIDTH)
        return result

    def unresolved_conflict_paths(self, *, cwd: Path, also: Sequence[str] = ()) -> list[str]:
        """
        Return conflict paths that are not safe to commit.

        During a merge, a conflicted file counts as resolved once it has no conflict marker lines.
        `also` keeps the paths that were conflicted at the start of the run, so staging them does
        not hide markers. A lone `=======` line (for example a heading underline) is not a marker.
        Outside a merge, every unmerged path is unsafe.
        """
        paths = self.unmerged_paths(cwd=cwd)
        if not self.merge_in_progress(cwd=cwd):
            return paths
        inspect = sorted(set(paths) | {p for p in also if p})
        minimums = self._marker_minimums(cwd=cwd, rels=inspect)
        return [
            p
            for p in inspect
            if _has_conflict_markers(cwd / p, minimum=minimums.get(p, _DEFAULT_MARKER_WIDTH))
        ]

    def add_all(self, *, cwd: Path) -> None:
        self._git(["add", "-A", "--", ".", ":(exclude).autocoder", ":(exclude).env"], cwd=cwd)
        forbidden = [
            p
            for p in self.staged_paths(cwd=cwd)
            if p == ".env" or p == ".autocoder" or p.startswith(".autocoder/")
        ]
        if forbidden:
            raise RuntimeError(f"refusing to stage excluded local paths: {', '.join(forbidden)}")

    def staged_paths(self, *, cwd: Path) -> list[str]:
        out = self._git(["diff", "--cached", "--name-only", "-z"], cwd=cwd)
        return sorted({p for p in out.split("\0") if p})

    def _cached_added(self, *, cwd: Path) -> set[str]:
        out = self._git(["diff", "--cached", "--name-only", "-z", "--diff-filter=A"], cwd=cwd)
        return {p for p in out.split("\0") if p}

    def _unwanted_merge_staged(self, *, cwd: Path, allowed: set[str]) -> list[str]:
        added = self._cached_added(cwd=cwd)
        return sorted(added - allowed)

    def stage_merge_resolution(
        self,
        *,
        cwd: Path,
        conflict_paths: Sequence[str],
        already_staged: Sequence[str],
    ) -> None:
        """
        Stage a resolved merge without publishing unrelated untracked files.

        Conflict paths and tracked edits are staged. Paths already staged when the
        conflict was recorded stay staged, including a new file from the other branch.
        Only additions outside that snapshot and the conflict paths are removed.
        Ignore rules never remove tracked merge content. Path arguments are literal,
        so a file named `*.txt` is that one file.
        """
        if conflict_paths:
            existing_conflicts = [p for p in conflict_paths if (cwd / p).is_symlink() or (cwd / p).exists()]
            missing_conflicts = [p for p in conflict_paths if not ((cwd / p).is_symlink() or (cwd / p).exists())]
            if existing_conflicts:
                self._git(["--literal-pathspecs", "add", "--", *existing_conflicts], cwd=cwd)
            if missing_conflicts:
                self._git(
                    ["--literal-pathspecs", "rm", "--cached", "--force", "--ignore-unmatch", "--", *missing_conflicts],
                    cwd=cwd,
                )
        self._git(["add", "-u"], cwd=cwd)
        allowed = set(conflict_paths) | set(already_staged)
        extras = self._unwanted_merge_staged(cwd=cwd, allowed=allowed)
        if extras:
            self._git(["--literal-pathspecs", "restore", "--staged", "--", *extras], cwd=cwd)
        if self._unwanted_merge_staged(cwd=cwd, allowed=allowed):
            raise RuntimeError(
                "merge staging left paths that are not part of the resolution; "
                "restore the worktree and reply retrigger"
            )

    def commit(self, *, cwd: Path, message: str) -> None:
        self._git(["commit", "-m", message], cwd=cwd)

    def _stream_blobs_batch(self, *, cwd: Path, blob_ids: Sequence[str]) -> Iterable[str]:
        if not blob_ids:
            return
        argv = ["git", "cat-file", "--batch"]
        timeout_s = _LOCAL_GIT_TIMEOUT_S
        deadline = time.monotonic() + timeout_s
        with tempfile.TemporaryFile(mode="w+b") as batch_in:
            for oid in blob_ids:
                batch_in.write(oid.encode("ascii") + b"\n")
            batch_in.seek(0)
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                stdin=batch_in,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            assert proc.stdout is not None
            assert proc.stderr is not None
            timed_out = threading.Event()
            stop_lock = threading.Lock()
            done = False

            def _on_timeout() -> None:
                with stop_lock:
                    if done:
                        return
                    timed_out.set()
                    _stop_process_group(proc)

            timer = threading.Timer(timeout_s, _on_timeout)
            timer.daemon = True
            timer.start()
            completed = False
            aborted = False
            try:
                for _oid in blob_ids:
                    header_raw = proc.stdout.readline()
                    if not header_raw:
                        if timed_out.is_set():
                            break
                        raise RuntimeError("unexpected EOF from git cat-file --batch")
                    parts = header_raw.decode("ascii", errors="replace").strip().split()
                    if len(parts) != 3 or parts[1] != "blob":
                        if timed_out.is_set():
                            break
                        raise RuntimeError(f"unexpected git cat-file --batch header: {parts!r}")
                    size = int(parts[2])
                    if size > _MAX_BLOB_BYTES:
                        raise RuntimeError("push blocked: an outgoing file exceeds GitHub's 100 MiB file limit")
                    remaining = size
                    tail = b""
                    while remaining > 0:
                        to_read = min(_SCAN_CHUNK_BYTES, remaining)
                        chunk = _read_exact(proc.stdout, to_read)
                        remaining -= len(chunk)
                        window = tail + chunk
                        latin1 = window.decode("latin-1")
                        yield latin1
                        if not latin1.isascii():
                            utf8 = _decode_utf8_chunk(window)
                            if utf8 is not None:
                                yield utf8
                        tail = window[-_SCAN_OVERLAP_BYTES:] if remaining > 0 else b""
                    # Each object payload in `git cat-file --batch` is terminated by a single LF.
                    _read_exact(proc.stdout, 1)
                if not timed_out.is_set():
                    completed = True
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                    aborted = True
                    raise
                if not timed_out.is_set():
                    raise
            finally:
                with stop_lock:
                    done = True
                timer.cancel()
                if timed_out.is_set() and not aborted:
                    stderr_bytes = proc.stderr.read()
                    proc.stdout.close()
                    proc.stderr.close()
                    raise CommandTimeout(
                        argv=argv,
                        timeout_s=timeout_s,
                        stderr=stderr_bytes.decode("utf-8", errors="replace"),
                    )
                if not completed:
                    if not timed_out.is_set():
                        _stop_process_group(proc)
                    proc.stdout.close()
                    proc.stderr.close()
                else:
                    remaining_wait = max(0.0, deadline - time.monotonic())
                    try:
                        returncode = proc.wait(timeout=remaining_wait)
                    except subprocess.TimeoutExpired as exc:
                        _stop_process_group(proc)
                        stderr_bytes = proc.stderr.read()
                        proc.stdout.close()
                        proc.stderr.close()
                        raise CommandTimeout(
                            argv=argv,
                            timeout_s=timeout_s,
                            stderr=stderr_bytes.decode("utf-8", errors="replace"),
                        ) from exc
                    stderr_bytes = proc.stderr.read()
                    proc.stdout.close()
                    proc.stderr.close()
                    if returncode != 0:
                        raise CommandError(
                            result=CmdResult(
                                args=argv,
                                returncode=returncode,
                                stdout="",
                                stderr=stderr_bytes.decode("utf-8", errors="replace"),
                            )
                        )

    def outgoing_scan_text(self, *, cwd: Path, exclude_refs: Sequence[str]) -> Iterable[str]:
        """
        Yield metadata and each new blob for scanning in bounded overlapped chunks via
        a single streaming `git cat-file --batch` pass.

        Blobs are read as latin-1, which decodes any bytes, so binary files are scanned
        without a bypass (secret patterns are ASCII). UTF-8 text is decoded as UTF-8 too.
        """
        revisions = ["HEAD", "--not", *exclude_refs, "--"]
        yield self._git(["log", "--format=%B", "--name-only", "--diff-merges=first-parent", *revisions], cwd=cwd)
        objects = self._git(["rev-list", "--objects", *revisions], cwd=cwd)
        yield objects  # Includes filenames even for empty or binary files.
        ids = [line.split(" ", 1)[0] for line in objects.splitlines() if line.strip()]
        if not ids:
            return
        metadata = self._runner.run(
            ["git", "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            cwd=cwd,
            input_text="\n".join(ids) + "\n",
            check=True,
            timeout_s=_LOCAL_GIT_TIMEOUT_S,
        ).stdout
        blob_ids: list[str] = []
        for line in metadata.splitlines():
            oid, kind, size = line.split()
            if kind != "blob":
                continue
            if int(size) > _MAX_BLOB_BYTES:
                raise RuntimeError("push blocked: an outgoing file exceeds GitHub's 100 MiB file limit")
            blob_ids.append(oid)
        yield from self._stream_blobs_batch(cwd=cwd, blob_ids=blob_ids)

    def push(self, *, cwd: Path, branch: str) -> None:
        self._git(
            ["push", "-u", "--", "origin", f"HEAD:refs/heads/{branch}"],
            cwd=cwd,
            timeout_s=_NETWORK_GIT_TIMEOUT_S,
        )

    def is_ancestor(self, *, cwd: Path, ancestor: str, descendant: str) -> bool:
        """
        Return True if `ancestor` is an ancestor of `descendant`.

        Uses `git merge-base --is-ancestor`: exit 0 is True, exit 1 is False,
        and any other non-zero exit code raises CommandError.
        """
        res = self._runner.run(
            ["git", "merge-base", "--is-ancestor", "--", ancestor, descendant],
            cwd=cwd,
            check=False,
            timeout_s=_LOCAL_GIT_TIMEOUT_S,
        )
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
        raise CommandError(result=res)


def ensure_local_excludes(*, repo_dir: Path, patterns: Iterable[str]) -> None:
    exclude_path = repo_dir / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = ""
    if exclude_path.exists():
        existing = exclude_path.read_text(encoding="utf-8")

    lines = {ln.strip() for ln in existing.splitlines() if ln.strip()}
    to_add = [p for p in patterns if p.strip() and p.strip() not in lines]
    if not to_add:
        return

    with exclude_path.open("a", encoding="utf-8") as f:
        if existing and not existing.endswith("\n"):
            f.write("\n")
        for pat in to_add:
            f.write(pat.strip() + "\n")


def ensure_worktree_env(*, managed_clone_dir: Path, worktree_dir: Path) -> None:
    src = managed_clone_dir / ".env"
    dst = worktree_dir / ".env"
    if dst.exists() or dst.is_symlink() or not src.exists():
        return

    # Never make a secret-bearing .env file more permissive than owner read/write.
    mode = src.stat().st_mode & 0o600 or 0o600
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dst, flags, mode)
    except FileExistsError:
        return
    fd_owned = True
    try:
        os.fchmod(fd, mode)
        with src.open("rb") as source:
            destination = os.fdopen(fd, "wb")
            fd_owned = False
            with destination:
                shutil.copyfileobj(source, destination)
    except BaseException:
        if fd_owned:
            os.close(fd)
        dst.unlink(missing_ok=True)
        raise
