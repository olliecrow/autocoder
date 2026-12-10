from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import quote

from ._runner import CommandError, CommandTimeout, Runner
from .security import redact_for_repo

_GH_TIMEOUT_S = 60.0
_GH_READ_RETRY_DELAYS_S = (0.5, 1.5)
_T = TypeVar("_T")


@dataclass(frozen=True)
class LabelDef:
    name: str
    color: str
    description: str


@dataclass(frozen=True)
class IssueSummary:
    number: int
    title: str
    url: str
    state: str
    updated_at: str
    labels: tuple[str, ...]
    author: str


@dataclass(frozen=True)
class IssueComment:
    id: str
    author: str
    body: str
    created_at: str
    updated_at: str
    url: str


@dataclass(frozen=True)
class IssueDetail:
    number: int
    title: str
    url: str
    state: str
    updated_at: str
    author: str
    body: str
    labels: tuple[str, ...]
    comments: tuple[IssueComment, ...]


@dataclass(frozen=True)
class PullRequestSummary:
    number: int
    title: str
    url: str
    state: str
    updated_at: str
    head_ref_name: str
    base_ref_name: str
    is_cross_repository: bool
    author: str
    body: str


@dataclass(frozen=True)
class PullRequestComment:
    id: str
    author: str
    body: str
    created_at: str
    updated_at: str
    url: str


@dataclass(frozen=True)
class PullRequestReview:
    id: str
    author: str
    body: str
    submitted_at: str
    state: str


@dataclass(frozen=True)
class PullRequestReviewComment:
    id: str
    author: str
    body: str
    created_at: str
    updated_at: str
    url: str
    path: str = ""
    line: int | None = None
    in_reply_to_id: str | None = None


@dataclass(frozen=True)
class PullRequestDetail:
    number: int
    title: str
    url: str
    state: str
    updated_at: str
    author: str
    head_ref_name: str
    base_ref_name: str
    is_cross_repository: bool
    merged_at: str | None
    body: str
    comments: tuple[PullRequestComment, ...]
    reviews: tuple[PullRequestReview, ...]
    review_comments: tuple[PullRequestReviewComment, ...] = ()


def _is_non_retryable_gh_error(exc: CommandError) -> bool:
    text = f"{exc.result.stderr}\n{exc.result.stdout}".lower()
    if "rate limit" in text:
        return False
    markers = (
        "http 401",
        "http 403",
        "http 404",
        "http 422",
        "unauthorized",
        "forbidden",
        "not found",
        "bad credentials",
        "could not resolve to a",
        "no pull requests found",
    )
    return any(marker in text for marker in markers)


def _is_already_exists_error(exc: CommandError) -> bool:
    text = f"{exc.result.stderr}\n{exc.result.stdout}".lower()
    return "already exists" in text or "already_exists" in text


def _rest_pr_is_cross_repository(it: dict[str, Any], *, repo: str | None) -> bool:
    if "isCrossRepository" in it:
        return it.get("isCrossRepository") is not False
    head_repo = ((it.get("head") or {}).get("repo") or {}).get("full_name")
    base_repo = ((it.get("base") or {}).get("repo") or {}).get("full_name")
    if not isinstance(head_repo, str) or not isinstance(base_repo, str):
        return True
    if not head_repo or not base_repo:
        return True
    if head_repo.casefold() != base_repo.casefold():
        return True
    if repo and head_repo.casefold() != repo.casefold():
        return True
    return False


def _pr_summary_from_json(it: dict[str, Any], *, repo: str | None = None) -> PullRequestSummary:
    if "merged_at" in it and it.get("merged_at"):
        state = "MERGED"
    else:
        state = str(it.get("state") or "").upper()
    head_ref_name = it.get("headRefName") or (it.get("head") or {}).get("ref") or ""
    base_ref_name = it.get("baseRefName") or (it.get("base") or {}).get("ref") or ""
    author = (it.get("author") or it.get("user") or {}).get("login", "")
    url = it.get("html_url") or it.get("url") or ""
    updated_at = it.get("updatedAt") or it.get("updated_at") or ""
    return PullRequestSummary(
        number=it["number"],
        title=it["title"],
        url=url,
        state=state,
        updated_at=updated_at,
        head_ref_name=head_ref_name,
        base_ref_name=base_ref_name,
        is_cross_repository=_rest_pr_is_cross_repository(it, repo=repo),
        author=author,
        body=it.get("body") or "",
    )


class GhClient:
    def __init__(
        self,
        *,
        runner: Runner,
        repo: str,
        redact: Callable[[str], str] = redact_for_repo,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._runner = runner
        self._repo = repo
        self._redact = redact
        self._sleep = sleep

    @property
    def repo(self) -> str:
        return self._repo

    def _run_idempotent_read(self, fn: Callable[[], _T]) -> _T:
        delays = _GH_READ_RETRY_DELAYS_S
        for attempt in range(len(delays) + 1):
            try:
                return fn()
            except CommandTimeout:
                if attempt >= len(delays):
                    raise
                self._sleep(delays[attempt])
            except CommandError as exc:
                if attempt >= len(delays) or _is_non_retryable_gh_error(exc):
                    raise
                self._sleep(delays[attempt])
        raise AssertionError("unreachable")  # pragma: no cover

    def _gh(
        self,
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
    ) -> str:
        args = list(args)
        for index, arg in enumerate(args[:-1]):
            if arg in {"--title", "--comment", "--body"}:
                args[index + 1] = self._redact(args[index + 1])
        if input_text is not None:
            input_text = self._redact(input_text)
        res = self._runner.run(
            ["gh", *args, "-R", self._repo],
            input_text=input_text,
            check=check,
            timeout_s=_GH_TIMEOUT_S,
        )
        return res.stdout

    def _gh_read(
        self,
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
    ) -> str:
        return self._run_idempotent_read(lambda: self._gh(args, input_text=input_text, check=check))

    def _gh_json(self, args: list[str], *, input_text: str | None = None) -> Any:
        out = self._gh_read(args, input_text=input_text)
        return json.loads(out)

    def _gh_api_paginated(self, endpoint: str) -> list[dict[str, Any]]:
        def _call() -> str:
            return self._runner.run(
                ["gh", "api", "--paginate", "--slurp", endpoint],
                check=True,
                timeout_s=_GH_TIMEOUT_S,
            ).stdout

        out = self._run_idempotent_read(_call).strip()
        if not out:
            return []
        raw = json.loads(out)
        if not isinstance(raw, list):
            return []
        items: list[dict[str, Any]] = []
        for entry in raw:
            if isinstance(entry, list):
                items.extend(it for it in entry if isinstance(it, dict))
            elif isinstance(entry, dict):
                items.append(entry)
        return items

    def authenticated_login(self) -> str:
        res = self._run_idempotent_read(
            lambda: self._runner.run(
                ["gh", "api", "user", "--jq", ".login"],
                check=True,
                timeout_s=_GH_TIMEOUT_S,
            )
        )
        login = res.stdout.strip()
        if not login:
            raise RuntimeError("unable to resolve the authenticated gh login")
        return login

    def repo_default_branch(self) -> str:
        # `gh repo view` does not support `-R/--repo`; the repository is a positional argument.
        res = self._run_idempotent_read(
            lambda: self._runner.run(
                [
                    "gh",
                    "repo",
                    "view",
                    self._repo,
                    "--json",
                    "defaultBranchRef",
                    "--jq",
                    ".defaultBranchRef.name",
                ],
                check=True,
                timeout_s=_GH_TIMEOUT_S,
            )
        )
        return res.stdout.strip()

    def ensure_labels(self, labels: Iterable[LabelDef]) -> None:
        existing_items = self._gh_api_paginated(f"repos/{self._repo}/labels?per_page=100")
        existing = {str(item.get("name") or "").casefold() for item in existing_items if item.get("name")}
        for lab in labels:
            if lab.name.casefold() in existing:
                continue
            try:
                self._gh(
                    [
                        "label",
                        "create",
                        lab.name,
                        "--color",
                        lab.color,
                        "--description",
                        lab.description,
                    ]
                )
            except CommandError as exc:
                if not _is_already_exists_error(exc):
                    raise
            existing.add(lab.name.casefold())

    def list_open_issues(self, *, label: str, limit: int | None = None) -> list[IssueSummary]:
        encoded_label = quote(label, safe="")
        payload = self._gh_api_paginated(
            f"repos/{self._repo}/issues?state=open&labels={encoded_label}&per_page=100"
        )
        issues: list[IssueSummary] = []
        for it in payload:
            # GitHub's REST /issues endpoint includes pull requests; exclude them.
            if "pull_request" in it:
                continue
            labels = tuple(sorted(lab["name"] for lab in (it.get("labels") or [])))
            issues.append(
                IssueSummary(
                    number=it["number"],
                    title=it["title"],
                    url=it.get("html_url") or it.get("url") or "",
                    state=str(it.get("state") or "").upper(),
                    updated_at=it.get("updated_at") or it.get("updatedAt") or "",
                    labels=labels,
                    author=(it.get("user") or it.get("author") or {}).get("login", ""),
                )
            )
            if limit is not None and len(issues) >= limit:
                break
        return issues

    def view_issue(self, *, number: int, include_comments: bool = True) -> IssueDetail:
        fields = [
            "number",
            "title",
            "url",
            "state",
            "updatedAt",
            "author",
            "body",
            "labels",
        ]
        if include_comments:
            fields.append("comments")

        it = self._gh_json(["issue", "view", str(number), "--json", ",".join(fields)])
        labels = tuple(sorted(lab["name"] for lab in (it.get("labels") or [])))

        comments: list[IssueComment] = []
        if include_comments:
            for c in (it.get("comments") or []):
                comments.append(
                    IssueComment(
                        id=c["id"],
                        author=(c.get("author") or {}).get("login", ""),
                        body=c.get("body") or "",
                        created_at=c.get("createdAt") or "",
                        updated_at=c.get("updatedAt") or "",
                        url=c.get("url") or "",
                    )
                )

        return IssueDetail(
            number=it["number"],
            title=it["title"],
            url=it["url"],
            state=it["state"],
            updated_at=it["updatedAt"],
            author=(it.get("author") or {}).get("login", ""),
            body=it.get("body") or "",
            labels=labels,
            comments=tuple(comments),
        )

    def issue_comment(self, *, number: int, body: str) -> None:
        # Pass the body via stdin to avoid putting large/multi-line content on the process command line.
        self._gh(["issue", "comment", str(number), "--body-file", "-"], input_text=body)

    def issue_add_labels(self, *, number: int, labels: Iterable[str]) -> None:
        for lab in labels:
            self._gh(["issue", "edit", str(number), "--add-label", lab])

    def issue_remove_labels(self, *, number: int, labels: Iterable[str]) -> None:
        for lab in labels:
            self._gh(["issue", "edit", str(number), "--remove-label", lab])

    def close_issue(self, *, number: int, comment: str | None = None) -> None:
        args = ["issue", "close", str(number)]
        if comment is not None:
            args.extend(["--comment", comment])
        self._gh(args)

    def list_prs(
        self,
        *,
        state: str = "open",
        head: str | None = None,
        limit: int | None = None,
    ) -> list[PullRequestSummary]:
        want_merged = state.lower() == "merged"
        api_state = "closed" if want_merged else state.lower()
        endpoint = f"repos/{self._repo}/pulls?state={quote(api_state, safe='')}&per_page=100"
        if head:
            head_filter = head if ":" in head else f"{self._repo.split('/', 1)[0]}:{head}"
            endpoint += f"&head={quote(head_filter, safe=':')}"
        payload = self._gh_api_paginated(endpoint)
        prs: list[PullRequestSummary] = []
        for it in payload:
            summary = _pr_summary_from_json(it, repo=self._repo)
            if want_merged and summary.state != "MERGED":
                continue
            prs.append(summary)
            if limit is not None and len(prs) >= limit:
                break
        return prs

    def search_open_prs_by_body_snippet(self, *, query: str, limit: int = 10) -> list[PullRequestSummary]:
        payload = self._gh_json(
            [
                "pr",
                "list",
                "--state",
                "open",
                "--limit",
                str(limit),
                "--search",
                query,
                "--json",
                "number,title,url,state,updatedAt,headRefName,baseRefName,isCrossRepository,author,body",
            ]
        )
        return [_pr_summary_from_json(it, repo=self._repo) for it in payload]

    def view_pr(self, *, number: int, include_comments: bool = True) -> PullRequestDetail:
        return self._view_pr(number=number, include_comments=include_comments)

    def _view_pr(self, *, number: int, include_comments: bool) -> PullRequestDetail:
        fields = [
            "number",
            "title",
            "url",
            "state",
            "updatedAt",
            "author",
            "headRefName",
            "baseRefName",
            "isCrossRepository",
            "mergedAt",
            "body",
        ]
        if include_comments:
            fields.append("comments")
            fields.append("reviews")

        it = self._gh_json(["pr", "view", str(number), "--json", ",".join(fields)])

        comments: list[PullRequestComment] = []
        reviews: list[PullRequestReview] = []
        review_comments: list[PullRequestReviewComment] = []
        if include_comments:
            for c in (it.get("comments") or []):
                comments.append(
                    PullRequestComment(
                        id=c.get("id") or "",
                        author=(c.get("author") or {}).get("login", ""),
                        body=c.get("body") or "",
                        created_at=c.get("createdAt") or "",
                        updated_at=c.get("updatedAt") or "",
                        url=c.get("url") or "",
                    )
                )
            for r in (it.get("reviews") or []):
                reviews.append(
                    PullRequestReview(
                        id=r.get("id") or "",
                        author=(r.get("author") or {}).get("login", ""),
                        body=r.get("body") or "",
                        submitted_at=r.get("submittedAt") or "",
                        state=r.get("state") or "",
                    )
                )
            raw_review_comments = self._gh_api_paginated(
                f"repos/{self._repo}/pulls/{number}/comments?per_page=100"
            )
            for rc in raw_review_comments:
                line = rc.get("line") if rc.get("line") is not None else rc.get("original_line")
                reply_to = rc.get("in_reply_to_id")
                review_comments.append(
                    PullRequestReviewComment(
                        id=str(rc.get("node_id") or rc.get("id") or ""),
                        author=(rc.get("user") or rc.get("author") or {}).get("login", ""),
                        body=rc.get("body") or "",
                        created_at=rc.get("created_at") or rc.get("createdAt") or "",
                        updated_at=rc.get("updated_at") or rc.get("updatedAt") or "",
                        url=rc.get("html_url") or rc.get("url") or "",
                        path=rc.get("path") or "",
                        line=int(line) if isinstance(line, int) else None,
                        in_reply_to_id=str(reply_to) if reply_to is not None else None,
                    )
                )

        return PullRequestDetail(
            number=it["number"],
            title=it["title"],
            url=it["url"],
            state=it["state"],
            updated_at=it["updatedAt"],
            author=(it.get("author") or {}).get("login", ""),
            head_ref_name=it["headRefName"],
            base_ref_name=it["baseRefName"],
            is_cross_repository=it.get("isCrossRepository") is not False,
            merged_at=it.get("mergedAt"),
            body=it.get("body") or "",
            comments=tuple(comments),
            reviews=tuple(reviews),
            review_comments=tuple(review_comments),
        )

    def create_pr(self, *, title: str, body: str, base: str, head: str) -> PullRequestDetail:
        # `gh pr create` prints the created PR URL on success (no JSON mode).
        out = self._gh(
            [
                "pr",
                "create",
                "--title",
                title,
                "--body-file",
                "-",
                "--base",
                base,
                "--head",
                head,
            ],
            input_text=body,
        ).strip()

        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if not lines:
            raise RuntimeError("gh pr create succeeded but returned no PR URL")
        pr_url = lines[-1]
        it = self._gh_json(
            [
                "pr",
                "view",
                pr_url,
                "--json",
                "number,title,url,state,updatedAt,author,headRefName,baseRefName,isCrossRepository,mergedAt,body",
            ]
        )
        return PullRequestDetail(
            number=it["number"],
            title=it["title"],
            url=it["url"],
            state=it["state"],
            updated_at=it["updatedAt"],
            author=(it.get("author") or {}).get("login", ""),
            head_ref_name=it["headRefName"],
            base_ref_name=it["baseRefName"],
            is_cross_repository=it.get("isCrossRepository") is not False,
            merged_at=it.get("mergedAt"),
            body=it.get("body") or "",
            comments=tuple(),
            reviews=tuple(),
            review_comments=tuple(),
        )

    def edit_pr(self, *, number: int, title: str | None = None, body: str | None = None) -> None:
        args = ["pr", "edit", str(number)]
        input_text = None
        if title is not None:
            args.extend(["--title", title])
        if body is not None:
            args.extend(["--body-file", "-"])
            input_text = body
        self._gh(args, input_text=input_text)

    def pr_comment(self, *, number: int, body: str) -> None:
        # Pass the body via stdin to avoid putting large/multi-line content on the process command line.
        self._gh(["pr", "comment", str(number), "--body-file", "-"], input_text=body)

    def close_pr(self, *, number: int, delete_branch: bool = False, comment: str | None = None) -> None:
        args = ["pr", "close", str(number)]
        if delete_branch:
            args.append("--delete-branch")
        if comment is not None:
            args.extend(["--comment", comment])
        self._gh(args)
