# autocoder spec

This document captures the current intended behavior of autocoder (the tool) at a product/spec level. It is expected to evolve; keep it evergreen and consistent with actual behavior.

Rationale for non-obvious choices belongs in `docs/decisions.md`; this spec focuses on behavior and contracts.

## Current decisions
- **opt-in label starts work**: a human applies a label to an issue to make it eligible; no extra approval gate beyond that label.
- **GitHub operations use `gh`**: GitHub metadata reads and mutations use the authenticated `gh` CLI. Attachment bytes are fetched only from approved GitHub-hosted HTTPS URLs.
- **local user identity**: GitHub actions (comments/labels/PRs) and git commits are performed as the locally authenticated user (whatever `gh` and local git config are set to).
- **allowlisted human (security)**: autocoder accepts instructions only from operator-configured GitHub logins (`allowed_github_logins` in config; deny by default until configured). It only claims issues authored by allowlisted users. For those issues, codex context is restricted to content authored by that same issue author: a trusted snapshot of the initial issue body captured when autocoder first owns the issue, plus issue-author comments/reviews. All other users' content (even if allowlisted) is ignored for codex input to reduce prompt-injection risk. Runtime must prepare a trusted local thread-context artifact containing only this filtered content, and codex must use that artifact as its instruction source instead of reading raw issue/PR comment bodies from live `gh` output. Later issue-body edits and PR title/body edits are not trusted instruction channels. Operationally, instruction updates must be posted as new issue-author comments/reviews; edits to existing comments/reviews are intentionally ignored as triggers. If an owned issue becomes disallowed (for example the issue author changes to a non-allowlisted login), autocoder stops work, removes lock labels best-effort, and cleans up local state. Even structured metadata (for example claim comments) must be ignored unless authored by an allowlisted login. Bot-authored comments are identified by the `[autocoder]` prefix and do not trigger new codex runs. Codex must also treat `[autocoder]` comments as status output (not instructions) and must scan earlier non-`[autocoder]` issue-author comments for actionable requirements and acceptance criteria.
- **comment prefix**: every automated GitHub comment starts with `[autocoder]` on its own line, then a blank line, then the message.
- **locking**: when autocoder takes an issue, it applies a lock/claim label and posts a claim comment (human-readable; may include machine-readable metadata).
- **claim label is not a stop signal**: removing `autocoder:claimed` alone does not stop work; autocoder may re-add it best-effort while the issue remains opted-in. To stop work, remove the `autocoder` label.
- **workspace isolation**: autocoder maintains its own repo checkout under `~/autocoder/` and uses **`git worktree` per issue** (one worktree/branch/PR per issue).
- **no pushing to base branch**: autocoder never pushes directly to the base branch (for example `main`) and never auto-merges PRs. It only pushes to its issue branches and opens/updates PRs.
- **stay up to date**: autocoder should regularly sync with the latest remote base branch and integrate updates into its issue branch (prefer merge over history rewrite).
- **startup sync first**: each run should start by fetching `origin` and checking for interrupted local work in the issue worktree before taking new feature actions.
- **runtime-owned Git writes**: before each codex run, autocoder merges `origin/<default-branch>` into a clean issue worktree outside the sandbox. Codex resolves conflicted file contents and verifies; it never fetches, commits, merges, or pushes. autocoder commits (completing any merge) and pushes after a `ready` decision.
- **extreme merge care**: when integrating latest `origin/<default-branch>` into an issue branch/PR branch, autocoder must act conservatively, verify thoroughly, and avoid regressions on both the issue branch and default-branch expectations.
- **attachments are in scope**: issue/PR attachments (docs/images/files) are part of the request; autocoder must fetch and incorporate them into the work.
- **post-merge cleanup**: after a PR is merged, autocoder should delete its local worktree(s) and delete local/remote issue branches.
- **sequential multi-issue per repo session**: within a single target repo, autocoder may own multiple issues at once, but it processes them sequentially (one codex run per issue worktree at a time) with strict per-issue isolation (branch/worktree/PR and fresh codex context per run).
- **multi-project via multi-process**: multiple repos are supported by running multiple autocoder sessions (for example, separate terminals), one per repo.
- **per-repo session lock**: autocoder holds a kernel file lock (`flock`) on `session.lock` for the target repo while running to prevent accidental concurrent sessions against the same repo; the lock file remains on disk as diagnostic metadata and stale PIDs never block restart.
- **no local system changes**: autocoder must not intentionally modify system files or global configuration; all actions should be confined to its managed workspace and the target repo.
- **public-project hygiene**: treat every committed artifact as public; do not commit secrets, private data, machine-specific details, or confidential material.
- **no command allow/deny list**: do not introduce an explicit per-command allowlist/denylist system.
- **codex runs headless with a pinned runtime profile**: run Codex CLI non-interactively with the model, reasoning, sandbox, and approval posture configured by autocoder.
- **stop signal**: autocoder must only act on issues that have the opt-in label `autocoder`; if `autocoder` is removed, autocoder must stop working on that issue.
- **issue close is authoritative**: if a human closes an issue, autocoder should stop and run cleanup (including closing its PR and deleting its branch/worktree).
- **poll interval is fixed**: polling runs every 1 minute (hard-coded default).
- **base branch default**: autocoder targets the repo's default branch and must stay up-to-date with `origin/<default-branch>`.
- **global + per-repo config**: support a global config file with optional per-repo overrides, but keep available options minimal.
- **instance id**: autocoder uses a local-only opaque UUID stored under `~/autocoder/instance_id` for claim comments/log correlation.
- **attachment size cap**: cap downloaded attachments at 200MB per issue (local-only); exceed => skip download and ask the human for an alternative.
- **start command**: autocoder is started with `autocoder run <repo-ssh-url>` (no extra required flags).
- **doctor helper command**: `autocoder doctor <repo-ssh-url> [--json]` runs non-mutating preflight checks for local tools, config/timeout/log-level/state/instance-id/clone validity, auth state, repository settings, and remote reachability.
- **dry-run helper command**: `autocoder dry-run <repo-ssh-url> [--json]` validates setup offline (config, allowlist, timeout, log level, and existing `state.json`, exiting `2` on invalid setup) and prints effective config, paths, clone/state presence, owned issues, and planned execution order without mutating state.
- **status helper command**: `autocoder status <repo-ssh-url> [--json]` inspects local session lock state (via non-blocking shared `flock`), managed clone presence, owned issues (worktree/git/log metadata), and orphaned worktrees with zero GitHub API calls and without mutating state.
- **label removal cleanup**: when `autocoder` is removed from an issue, autocoder stops and cleans up local state (delete local worktree/branch/artifacts). It should also remove lock labels (`autocoder:claimed`, `autocoder:needs-info`) best-effort. It must not close PRs, close issues, or delete remote branches.

## Definitions
- **autocoder**: the local automation/orchestrator being built in this repo.
- **codex**: OpenAI Codex, used as the coding agent that edits code, runs tests, etc.
- **target repo**: the single GitHub repo + local working copy that a given autocoder instance is allowed to operate on.
- **human**: one or more repo contributors collaborating with autocoder via GitHub Issues and PRs.

## Naming conventions
- The project/tool name is always written as `autocoder` (all lowercase, one word) in docs, labels, branches, and automated comments.
- User text may contain variants or typos (for example `AutoCoder`, `auto-coder`, `autocoder`); autocoder should be tolerant when interpreting human intent, but it should emit the canonical spelling in its own communications.

## Goal
Use GitHub Issues and Pull Requests as the primary interface for human-agent collaboration on a target repo, while codex runs locally to implement and verify changes, and autocoder commits, pushes, and opens the PR.

## Non-negotiable properties
- **repo-scoped**: an autocoder instance works on exactly one target repo; it must not modify or operate on other repos on disk.
- **issue-driven**: work starts from GitHub Issues (or explicit PR events tied back to an issue).
- **single work item mapping**: one issue -> one working branch -> one PR.
- **explicit locking**: when an issue is being handled, it enters a lock/claimed state to avoid multiple agents colliding.
- **async-friendly**: autocoder can pause/wait for human responses, CI, or reviews; it should be able to recover after laptop sleep/restart by re-scanning GitHub state.

## High-level workflow
1. **detect**: discover candidate issues/PR events that require action.
2. **claim/lock**: atomically (best-effort) mark an issue as claimed so other agents back off.
3. **spec phase**:
   - read the issue, relevant code, prior issues/PRs, and tests.
   - ask clarifying questions via issue comments (tag/mention the human when input is needed).
   - continue until requirements are sufficiently clear to proceed end-to-end.
4. **implementation phase**:
   - ensure there is exactly one working branch for the issue (create one if needed; otherwise resume the existing one).
   - run codex locally to implement the change end-to-end, including verification (tests/checks).
   - keep the issue updated with explicit progress.
5. **PR phase**:
   - ensure there is exactly one PR associated with the issue (open one if needed; otherwise resume the existing one).
   - monitor/respond to CI failures and review comments; iterate until merge-ready.
6. **complete/unlock**:
   - once merged (or explicitly closed), post a final summary.
   - ensure the issue is closed (prefer automatic closure by including `Fixes #<n>` in the PR body).
   - remove/clear lock state and any “in progress” labels.

## Issue selection and locking
Desired behavior:
- issues autocoder may act on should be explicitly opt-in (via label).
- when an issue is claimed, it should be visibly “owned” by a specific autocoder instance to prevent collisions.

Lock representation:
- a lock/claim label (required)
- a structured claim comment (required; include who/where claimed it)

Collision handling:
- if autocoder observes an issue already claimed by another instance, it must not proceed.
- if a claim race occurs, autocoder should detect it and back off.

Issue selection:
- within a repo session, multiple issues may be claimed/owned concurrently, but they are processed sequentially.
- when multiple open issues have label `autocoder` and are not `autocoder:claimed`, claim them deterministically (default: lowest issue number first). Each issue gets its own worktree/branch/PR.
- when multiple owned issues have actionable triggers in the same poll, run codex sequentially for each issue (fresh context each run).

Existing issues:
- issues may have substantial prior human discussion before `autocoder` is applied.
- on claim, autocoder must read existing context from the issue author only (issue-author comments/reviews and issue-author attachments) and then proceed as normal.

### Labels
Minimal label set:
- `autocoder`: opt-in / queued by a human.
- `autocoder:claimed`: issue is actively owned by an autocoder instance.
- `autocoder:needs-info`: autocoder is waiting on human clarification.

Bootstrap behavior:
- on first run for a repo, autocoder creates missing labels (name, color, description) via `gh` if the authenticated user has permission.

### Claim comment
Requirements:
- posted immediately after successfully claiming an issue.
- must be human-readable.
- must not include sensitive local machine details (avoid hostnames and absolute local paths).

Required content:
- reference to the issue branch name (for example `autocoder/issue-123-short-slug`)
- an opaque instance id (random UUID stored locally) to disambiguate concurrent sessions
- current state (`claimed`, `needs-info`, etc)

## State machine
Represented on GitHub via labels and/or structured comments.

Core states:
- `queued`: eligible for autocoder to pick up.
- `claimed`: locked to a specific autocoder instance; no other agent should work it.
- `needs-info`: waiting for human clarification.
- `ready`: spec is sufficiently clear; implementation can start.
- `in-progress`: actively implementing in local workspace.
- `pr-open`: PR exists; work continues via PR review/CI loop.
- `done`: merged/closed and summarized.

## Triggers and catch-up
Autocoder should support a polling-based baseline:
- poll GitHub every 1 minute for new events (issues/PRs/comments/CI signals as needed).
- on startup (or wake), perform a catch-up scan so missed events during sleep are processed.

### Polling
Default:
- poll interval: 1 minute.

Token-awareness requirement:
- the polling loop must not require starting a codex session unless there is actionable work.
- use `gh`-based metadata checks (labels, updated timestamps, new comments) to decide whether to invoke codex.

## Config
Autocoder should keep configuration simple.

Layering:
- global defaults: `~/autocoder/config.toml`
- per-repo overrides: `~/autocoder/repos/<owner>/<repo>/config.toml`

Prefer hard-coded defaults where possible; only introduce config when it removes real friction (for example: who to @mention when input is needed).

Supported keys:
- `allowed_github_logins`: list of GitHub logins autocoder is allowed to trust for issue authorship / PR mutation checks. Default: empty (deny until configured).
- `mentions`: list of GitHub logins autocoder may tag when it needs input.
- `codex_sandbox`: Codex execution sandbox mode (`"workspace-write"` default, or `"danger-full-access"` explicit opt-in).

Validation:
- Unknown keys in global or per-repo TOML files are rejected with a clear error naming the source file and supported keys.
- Malformed TOML raises a `ValueError` naming the source file.
- Invalid `codex_sandbox` values fail setup validation and name the source file.

## Git defaults
- base branch: repo default branch
- remote base ref: `origin/<default-branch>` (fetch regularly)
- branch naming: `autocoder/issue-<n>-<slug>`
- PR title: `issue #<n>: <issue title>`

## Issue-branch-PR mapping
Invariant:
- one issue -> one branch -> one PR.

If an issue already has an open PR at the moment it is labeled `autocoder`, autocoder should resume that PR rather than creating a second one (when it is safe to adopt: same-repo PR, allowlisted PR author, and the PR ownership rule below passes).

Branch ownership and safety:
- prefer branches matching `autocoder/issue-<n>-*`.
- autocoder must not push to branches that it cannot verify are safe to mutate (for example, a PR from a fork).
- autocoder only pushes to PR branches when the PR is not cross-repository, the PR author is allowlisted, and `pr.author == issue.author`. One exception: autocoder's own PR, authored by the authenticated `gh` login (resolved at startup; if that fails, the exception is off) on the claimed `autocoder/issue-<n>-*` branch, is trusted even when another allowlisted login opened the issue. Otherwise it should skip pushing and ask for clarification.
- autocoder must not adopt or mutate PRs authored by non-allowlisted logins; apply the ownership rule above, ignore untrusted PRs silently, and report allowlisted author conflicts once. Missing or null cross-repository flags fail closed.
- if autocoder cannot safely determine a single PR/branch to use (for example, multiple open PRs), it should ask a single clear question in the issue and stop until answered.

Resuming after stop:
- if an issue is re-labeled after a prior stop, autocoder should attempt to find and resume the existing open PR/branch for that issue.
- if an issue is already `autocoder:claimed`, autocoder should only resume it when the claim comment indicates the same local instance id; otherwise it must back off.

## Default branch discovery
Autocoder should determine the repo default branch using the most reliable source available.

Preferred approach:
- use `gh repo view --json defaultBranchRef` and read `.defaultBranchRef.name`.

Fallback (if `gh` is unavailable/offline):
- use `git symbolic-ref --short refs/remotes/origin/HEAD` in the managed clone and strip the `origin/` prefix.

## Codex integration
Codex is run locally via Codex CLI (not the desktop app) and uses the local user's authentication/subscription.

Invocation principles:
- codex runs non-interactively for discrete steps (for example: spec questions, implementation, PR fixes).
- avoid invoking codex during idle polling; only invoke it when there is new actionable input.
- run codex with the explicit execution posture defined by autocoder.
- pin codex to `gpt-5.6-sol` with reasoning effort `high` for every invocation.
- run codex without interactive approvals in `workspace-write`; unrestricted execution requires explicit config opt-in.
- bound each invocation with a wall-clock timeout (default 36000s / 10h). `AUTOCODER_CODEX_TIMEOUT_S` may set a positive integer override; invalid or non-positive values fail startup.
- treat each codex invocation as fresh/stateless; codex must re-acquire context each run via the prompt's memory/context map (docs, local state/artifacts, and GitHub issue/PR threads).
- discover repository skills under `.agents/skills/` and installed local Codex skills, then include the catalog in each prompt.
- use only the smallest set of skills that materially helps the task; an empty catalog is valid.
- keep the runtime prompt concise and direct. Let the repository, trusted issue context, and task risk determine the depth of planning and verification.
- prioritize autonomous resolution when confidence is high; interrupt humans only for true blockers or material trade-offs.
- when human input is required, ask the fewest focused questions needed to resolve the material decision.
- ensure humans stay in the loop: every codex invocation should produce a clear GitHub status update (issue comment, and PR comment when relevant) so a human can understand what happened and what comes next by reading the thread.
- when issue-author instructions change and autocoder is about to invoke codex, post an immediate lightweight acknowledgment comment (for example `:eyes:`) before the longer codex run completes.
- status updates should be explicit about current state, context (branch/PR), what triggered the run, what was checked/done, and what happens next.
- keep prompt injection minimal: include identifiers/refs (issue number, branch, PR number, trigger reason, skills), and require codex to consume runtime-generated trusted issue/PR thread context instead of raw live thread bodies.
- include a memory/context map in every codex prompt so codex is reminded where durable and ephemeral context lives, and can proactively fetch/read it.
- treat default-branch advancement as a codex trigger: when `origin/<default-branch>` moves ahead of the active issue branch, merge it and invoke codex to verify the result. Make one attempt per default-branch SHA; if the branch is still behind, post one notice. New issue-author input allows another attempt.
- treat local interrupted work as a codex trigger: if an owned issue worktree is dirty or has an in-progress git operation after restart/failure, invoke codex to recover and continue. Do not start recovery again for local state that a completed run left; wait for new issue-author input.
- if new trusted issue-author comments/reviews arrive while codex is running, do not advance issue/PR "last seen" cursors past that newer trusted activity; schedule a follow-up codex run so the new input is processed.
- autocoder commits and pushes remaining changes after a `ready` decision; it does not create empty commits.
- codex should assume each run may be the last before interruption; preserve durable context in repo docs and return `ready` once verified changes exist.

Default sandbox posture:
- `codex -a never -m gpt-5.6-sol -c model_reasoning_effort="high" exec -s workspace-write -C <worktree> --output-schema <schema> --output-last-message <output> -`

Structured output validation and failure reporting:
- Runtime validates the structured JSON written to `--output-last-message` against the required schema (`decision` in `{"needs_info", "ready", "no_action"}`, nullable string fields, and list-of-strings `tests_ran`); missing, empty, malformed, or schema-invalid payloads raise `CodexOutputError`.
- On Codex failure (including `CodexOutputError`, timeout, or non-zero exit), autocoder posts a redacted `[autocoder]` issue update with `duration_s`, the relative local log pointer `.autocoder/plan/codex-run.log` (never copying log lines to GitHub), and error-specific hints, and applies `autocoder:needs-info` best-effort.
- On post-Codex failure, autocoder posts a structured `"run failed"` status update with `context` (`branch`, `pr`), `what happens next` (`retrigger`), allowlisted mentions, and local-path/secret redactions.

Notes:
- autocoder itself still uses `gh` and `git` outside the codex sandbox; keep those operations repo-scoped.
- Subprocess timeouts are bounded by default: `gh` commands use 60s (with 2 retries at 0.5s and 1.5s for transient failures/timeouts on idempotent reads only, never mutations); local `git` commands use 120s, network `git` commands (`fetch`, `push`) use 300s, and `git clone` uses 600s.

## Long-running and iterative work
Not all issues can be completed in a single codex run. Example: submitting a cluster job and waiting for completion.

Required behavior:
- autocoder may run in a loop: act -> wait -> re-check -> act, until exit criteria are met.
- waiting should be cheap: prefer polling external state (cluster status, CI status, new GitHub comments) without invoking codex unless reasoning/edits are required.
- on restart/catch-up, autocoder must be able to resume long-running work by re-deriving current state from GitHub + local workspace state.

## Workspace model
Autocoder needs a reliable way to operate on the target repo:
- maintain its own managed checkout under `~/autocoder/` (not the human's checkout).
- create per-issue branches and per-issue worktrees (`git worktree`).
- avoid stepping on unrelated local changes (prefer a clean, autocoder-owned workspace).

Decision:
- maintain a dedicated autocoder-managed checkout and use worktrees per issue.

### Repo bootstrap
How a session starts:
- the user launches autocoder for a repo by providing the repo clone URL (SSH form recommended).

Managed checkout behavior:
- if an autocoder-managed checkout already exists for that repo, reuse it and do not reset/overwrite it.
- if no checkout exists, clone it under `~/autocoder/` and use that directory going forward.

Note:
- multiple repos are handled by running multiple autocoder sessions, each with its own managed checkout and polling loop.

### Local directory layout
Goal: predictable structure while avoiding leaking local machine details into GitHub comments.

Layout:
- `~/autocoder/repos/<owner>/<repo>/repo/` (the managed clone)
- `~/autocoder/repos/<owner>/<repo>/worktrees/issue-<n>/` (per-issue worktrees)
- `~/autocoder/repos/<owner>/<repo>/state/` (local state, cursors, caches)

Do not include these absolute paths in issue/PR comments.

## Local artifacts and attachments
Autocoder needs per-issue local scratch space for:
- downloaded issue/PR attachments
- codex transcripts / prompts (optional)
- derived notes and intermediate artifacts

Decision:
- store these under a per-worktree directory named `.autocoder/` inside the issue worktree.
- ensure `.autocoder/` is ignored by git in the autocoder-managed checkout so it is never accidentally committed.

Ignore mechanism:
- do not require changing the tracked `.gitignore` of the target repo.
- prefer adding `.autocoder/` to the local exclude file in the autocoder-managed checkout (for example via `.git/info/exclude`) so it remains local-only.

Attachment handling requirements:
- detect and download attachments linked from issue-author comments/reviews into `.autocoder/artifacts/`; ignore attachment links from issue/PR bodies and from other users.
- perform attachment extraction/filtering in runtime (not prompt-only behavior), and persist a deterministic local manifest at `.autocoder/artifacts/attachments-manifest.json`.
- on each sync, prune stale manifest entries and delete stale attachment files under `.autocoder/artifacts/` when they are no longer referenced by trusted issue-author content.
- treat attachments as part of the requirements/spec for the issue.
- do not commit attachments unless they are explicitly needed for the change (treat them as inputs by default).
- when attachments may contain sensitive or confidential data, keep them local-only and avoid quoting raw sensitive contents in issue/PR comments.
- enforce a per-issue download limit (200MB total).

Allowed attachment types:
- download any file type that is linked and retrievable through the guarded HTTPS downloader.
- for safety, only auto-download from GitHub-hosted HTTPS URLs by default (repo host + known GitHub attachment hosts).
- skip external URLs and ask the human to re-attach via GitHub when needed.
- never execute attachments.
- do not automatically extract archives unless the issue explicitly requires it.

Retention:
- `.autocoder/` contents are local-only and are deleted on local cleanup (PR merged, issue closed, or stop via label removal).

Sharing outputs:
- default: summarize results in issue/PR comments.
- attach raw files only when they belong in the repo (commit them) or when a repo-specific workflow provides an explicit storage location.

`.autocoder/` layout (all runtime-written files use atomic mode `0600`):
- `.autocoder/artifacts/`: downloaded inputs and output artifacts (local-only).
  - `trusted-thread-context.json`: runtime-generated trusted initial issue-body snapshot plus filtered issue-author non-bot comments, PR comments, PR reviews, and inline PR review comments.
  - `attachments-manifest.json`: downloaded attachment metadata and skip reasons.
- `.autocoder/plan/`: the current Codex prompt (`codex-prompt.txt`), output schema (`codex-output-schema.json`), last structured result (`codex-last-message.json`), and streamed worker log (`codex-run.log`) (local-only).

## Terminal logging
Autocoder should emit structured, high-signal logs to stderr so an operator can understand what it's doing while polling.

Requirements:
- include timestamp, severity level, and key context (repo, issue, branch, PR, trigger reasons) when applicable.
- log at least one line per poll iteration, including explicit idle/skip reasons.
- default verbosity should be useful but not spammy; configure via `AUTOCODER_LOG_LEVEL` (`debug`, `info`, `warn`, `warning`, `error`; default `info`), evaluated dynamically at runtime and validated during setup (`run`, `doctor`, `dry-run`).
- never print `.env` contents into logs.
- avoid logging large free-form text bodies (for example issue/PR comment bodies); prefer passing them via stdin to `gh` using `--body-file -` when supported.

## Environment variables and `.env` propagation
Many repos rely on local `.env` files that are intentionally not committed. `git worktree` does not copy untracked files into new worktrees.

Requirements:
- autocoder inherits the local process environment by default (shell env vars, login session, etc).
- when creating a new issue worktree, autocoder should ensure a `.env` file exists in the worktree root if one is available.
- autocoder must never print `.env` contents into issue/PR comments or logs.
- `.env` must never be committed.

Behavior:
- treat the managed clone's `.env` file (if present) as the canonical source for the repo session.
- on worktree creation:
  - if `<worktree>/.env` already exists, do nothing.
  - else if `<managed-clone>/.env` exists, copy it into `<worktree>/.env`.
  - else do nothing (and allow downstream commands to fail normally; autocoder may then ask the human to provide `.env` setup instructions if needed).

Ignoring:
- ensure `.env` is locally ignored via the managed clone's local exclude mechanism (same approach as `.autocoder/`), so it cannot be accidentally committed.

## Syncing with humans' work
Assumptions:
- humans may be committing and merging PRs to the base branch while autocoder is working.

Required behavior:
- autocoder periodically fetches from remote and integrates the latest base branch changes into its issue branch.
- prefer merge from base branch into the issue branch over rebasing/history rewrite (keeps history stable for a long-running PR).
- if merges produce conflicts, autocoder leaves them in the worktree; codex resolves them and reports the resolution clearly in the PR/issue.
- when merge-syncing from base branch, treat it as high risk: inspect conflicts carefully, run relevant verification after merge, and return `ready` (which pushes the merge) only when confidence is high that neither the issue branch behavior nor merged base-branch behavior regressed.

Codex cannot stage, so the index stays unmerged after it edits conflicted files.
On `ready` during a merge, autocoder checks the paths that were conflicted when
the run started, even if Codex staged them. A line that starts with `<`, `|`, or
`>` repeated for the file's `conflict-marker-size` (default 7) blocks the run.
A shorter configured size is honored, and any longer run still counts, so a wide
marker cannot be committed. diff3 and zdiff3 base sections (`|||||||`) count.
A line of only `=` characters does not. Nothing is committed or pushed, and one
notice per run lists the files and asks for `retrigger`.
When the check passes, autocoder stages those conflicted paths and runs
`git add -u` for tracked edits. Paths the merge had already staged stay staged,
including a new file from the other branch. Other new paths are taken out of
the index. Those path arguments are literal, so a file named `*.txt` is one file.
Ignore rules never remove tracked merge content. autocoder scans the index and does not commit
if one of those paths is still staged. It then requires no unmerged paths,
commits the merge, and pushes. A dirty worktree that is not in a merge still
uses `git add -A`. A conflict without marker text (binary or modify/delete)
counts as resolved by the file state Codex leaves. Outside a merge, any
unmerged path blocks the run.

A clean merge followed by no_action or needs_info stays local. The default SHA
cursor records an attempt, not publication. When the remote issue branch exists
and is still behind, post at most one sync notice per default-branch SHA. A
branch that was never pushed gets no notice; its first push publishes the merge.

## Communication contract
Goals:
- be explicit about current state, what was tried, what remains, and what input is needed.
- ask high-leverage questions only (educated by the codebase and prior context).

Minimum communication behaviors:
- all automated comments are prefixed with:
  - first line: `[autocoder]`
  - second line: empty
- when waiting for human input: tag/mention the configured human(s).
- when starting material implementation: post a short plan and checkpoints.
- when opening a PR: link it from the issue and summarize what changed and how it was verified.
- keep PR title/body aligned with the current state and scope; update them when scope materially changes (avoid spam edits).
- include an issue-closing reference in the PR body by default:
  - `Fixes #<issue-number>`
- do not include sensitive local machine details in GitHub comments (hostnames, absolute local paths, secrets).
- avoid posting confidential or sensitive business/user data in issue/PR comments; summarize at a safe level when possible.

## Safety boundaries
- operate only within the configured target repo root.
- do not run destructive operations outside autocoder-owned issue resources.
- allowed destructive operations are limited to owned worktree/branch cleanup paths documented in this spec (for example local issue worktree removal and autocoder-managed issue branch deletion on stop/close/merge).
- keep credentials local; do not print secrets into issue/PR comments.
- do not commit secrets, tokens, private keys, or confidential internal information into repo files, docs, or notes.
- codex has no approval prompts; unrestricted local execution requires explicit opt-in. A worktree is an isolation mechanism for Git changes, not an operating-system security boundary.
- only allow identities trusted at the level of local code execution, use least-privilege credentials, and run against trusted repositories.

## Out of scope
- coordinating multiple target repos from one instance.
- multiple PRs per issue (unless explicitly allowed later).
- non-GitHub forges (GitLab, etc).

## Private state and setup validation

Create the autocoder home directory with mode `0700` and the instance ID, state file, and runtime artifacts atomically with mode `0600`; tighten existing modes. Reject invalid repo URLs, unknown/malformed config, invalid `AUTOCODER_LOG_LEVEL`, invalid timeout, invalid state, and empty allowlists before locking or external actions. Return status 2 with a short error. Read the timeout and log level at runtime, so help works with invalid environment variables.

## PR trust, retries, and branch safety

Ignore fork and non-allowlisted PRs without GitHub comments. Filter candidates before counting them. Search issue references once per ownership state; check exact issue numbers and the issue author. Report trusted conflicts and closed PRs once per situation.

Never adopt the branch currently checked out by Codex. Before committing or pushing, require the expected issue branch (or a trusted PR head), never the default branch. Push `HEAD:refs/heads/<expected-branch>`.

Consume input before post-run actions and cursor refresh. An interrupt (Ctrl-C or SIGTERM) during a run restores the input cursors, so a restart handles the same input. If these actions fail, keep a failure flag and require new issue-author input (`retrigger`) before another run, even with dirty files or pending base sync. Report the failure once per run (polls without new input stay quiet) and add needs-info on a best-effort basis.

## Attachment URL boundary

Fetch only GitHub attachment paths and image hosts. Raw content must belong to the target repo. Allow the GitHub user-asset S3 host only as a redirect target. Strip credentials across hosts; send tokens only to the initial repo host or same-repo raw content. Never fetch issue, PR, or documentation HTML links. Record skipped URLs and reasons in the attachment manifest. Private attachment authentication is unverified; commit inaccessible files to the issue branch instead.

## Redact outgoing text

Redact known token formats (GitHub, AWS, OpenAI/Anthropic-style `sk-`, Slack tokens and webhooks, JWT, Google API, GitLab, Stripe live, npm, PyPI, Hugging Face) and private keys (a `BEGIN ... PRIVATE KEY` header alone is enough) in every GitHub title, body, and comment. A lowercase hyphenated `sk-` identifier is not a token. A known token matches only at the start of the text or after a character other than a letter, digit, `_`, or `-`. Also redact exact values of at least eight characters from secret-named environment variables (a `_`-separated name part is `KEY`, `APIKEY`, or `PASS`, or ends with `TOKEN`, `SECRET`, `PASSWORD`, or `PASSWD`) and all assignments in the managed clone `.env`. A name with a `CACHE` part whose only secret-shaped part is `KEY` is not secret. An all-letter value is not an exact secret. Apply the same filter to generated commit messages. Redaction is defense in depth; never give the worker unrelated credentials.

Before each push, scan outgoing commit messages, filenames, and new blob contents
(`HEAD --not origin/<default-branch> origin/<branch>`). Block known token formats
and secret-named environment or `.env` values of at least eight characters.
Binary and large blobs are scanned byte for byte (read as latin-1; UTF-8 text is
also decoded as UTF-8), so they need no override. Only blobs over GitHub's 100 MiB
file limit block the push. Only new Git objects are read; unchanged upstream blobs
are excluded. Git failures block the push. Encoded, transformed, or UTF-16
secrets are not detected.

Security CI runs weekly and on pushes/PRs. It checks commit messages, paths, and
added file lines, including merge changes against the first parent. Binary and
`-diff` files are scanned as text. Invalid ranges and scan errors fail the check.
A gitleaks log that reports an error fails the check. A zero scanned-commit count
fails only when the range contains a commit that adds lines. Deletion-only,
rename-only, mode-only, and empty commits can report zero.
A missing, zero, or unknown push base (and the weekly run) scans all history
reachable from the tip; the pre-push hook does the same for a new branch.
The shell text policy matches GitHub token prefixes, Anthropic `sk-ant-oat01-`
and `sk-ant-api03-` keys, OpenAI `sk-proj-` keys, generic `sk-` tokens, and
JWTs. Each shape needs the same left boundary, so `task-<sha>`, `mask-<id>`,
and `risk-proj-<name>` stay ordinary text. The path checker checks each match independently. The gitleaks home-path rule
reports `home/<name>` and `Users/<name>` without the leading slash, so the
default allowlist does not hide them. Placeholder names stay allowed. Windows
paths use a separate rule.

## Execution isolation default

Default to `codex_sandbox = "workspace-write"`. Keep unrestricted execution as an explicit `danger-full-access` opt-in for isolated workers. This changes earlier behavior: sandboxed tasks can fail when they need network or external filesystem access. autocoder performs its own commit and push outside the sandbox. Use a single-repo fine-grained GitHub token, a repo deploy key, and default-branch protection. Trust repo writers and allowlisted issue authors at code-execution level. No live Codex run was used to validate sandbox-dependent task capabilities.

## Bounded worker output and process lifetime

Stream worker output to `.autocoder/plan/codex-run.log` with mode `0600`, replacing the previous log. Never send the log to GitHub. Run the worker and every other command autocoder starts (`git`, `gh`) in a new session (own process group, no controlling terminal; stdin is empty unless autocoder sends input, so commands cannot prompt). On timeout or interruption, send SIGTERM to the group so git can remove its lock files, wait (10 s for the worker, 5 s otherwise), then SIGKILL what remains. This bounds output memory and prevents abandoned commands and stale locks after a cancelled run. A lock left after the SIGKILL fallback is not removed automatically.

## Claims converge before execution

Post the claim comment before adding the claimed label, so a failed comment cannot leave a labelled orphan. Read claims back after claiming and before worker execution. If another instance owns the latest valid allowlisted claim, stop local work without changing shared labels or PRs. Accept only issue-specific autocoder branch names from claim comments.

## Local lock and bootstrap

Use a kernel file lock for the session lifetime. Keep the lock file after release; its content is diagnostic only. A stale PID never blocks startup. Discover the fallback default branch from the local `origin/HEAD` symbolic ref. Create missing labels only; preserve existing colors and descriptions.

## Doctor, dry-run, and status checks

- `doctor [--json]` fails on invalid or empty trust config, unknown config keys, invalid timeout or log level, invalid state file, unreadable/empty instance id, broken or mismatched managed clone, disabled issues, insufficient repo permission, or missing Git identity. It warns on classic broad token scopes and `codex_sandbox = "danger-full-access"` without printing tokens or identity values. Warnings do not change the exit status. All checks are read-only.
- `dry-run [--json]` validates setup offline (repo URL, config, non-empty allowlist, timeout, log level, and existing `state.json`), returning exit `2` on invalid setup, and emits effective config, paths, clone/state presence, owned issues, and planned order.
- `status [--json]` performs strictly read-only local inspection (zero GitHub API calls, safe while `autocoder run` is active) using a non-blocking shared `flock` probe on `session.lock`, reporting lock status, managed clone presence, owned issue state/worktree/log metadata, and orphaned `issue-*` worktrees.

## State schema

Only the multi-issue `issues` state schema is supported. Reject legacy single-issue files with a clear setup error; remove the old state file to start fresh. Validate retry and PR-search flags as booleans. Aggregate trusted PR author conflicts into one notice per candidate set.

PR discovery skips head lookups when the remote branch does not exist. PR summaries include trust fields, so untrusted candidates need no detail request. The issue-reference search runs once per ownership state.
