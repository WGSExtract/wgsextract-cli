---
name: ci-pr-autopilot
description: Use when the user wants an autonomous PR babysitter to monitor CI and review feedback, make safe fixes, push follow-up commits, resolve handled threads, rerun checks, and merge only when clean.
---

# CI PR Autopilot

Follow [PR babysitting](../../../AGENTS.md#babysitting-a-pr); the
[collaborator policy](../../../AGENTS.md#collaborator-prs) takes precedence.
Use the [readiness and certification runbook](../../../docs/ci_routing.md#certifying-a-pr)
for exact-head gates, local checks and hosted fallback.

1. Verify the target, owner, worktree status and remote head. Work only in
   the PR's dedicated worktree and preserve unrelated edits. Use `.dev_id` if
   present; otherwise match the authenticated `gh` account to the PR owner.
   Set identity per commit with `git -c user.name=… -c user.email=… commit`.
   Never amend pushed commits, delete branches, change repository settings or
   global Git configuration, force-push, skip hooks, use admin override, or
   bypass branch protection or the merge queue.
2. Read PR state, checks and review threads. Fix valid feedback and proven CI
   failures in one scoped, locally validated batch. Stop for out-of-scope
   design decisions, unavailable credentials or persistent infrastructure failures.
   Agents never apply or remove `no-regression-test`; post the reason on the PR and wait for the owner.
3. Use GitHub GraphQL for thread IDs and resolution. Before resolving a thread,
   verify that its fix is on the remote head or reply directly with
   `(AI): Reason: <concise factual explanation>` for declining the change.
4. If the user asked to keep drafts, stop after the draft handoff. Only a
   draft this skill opened may proceed without separate readiness authorization.
   Settle exact-head review before certification and readiness, then confirm
   the new ready run is visible. Transfer waits to an owned watcher.
5. Before enqueueing, recheck head, checks, latest reviews, required approvals,
   unresolved material threads and mergeability. Never proceed with a dirty
   worktree, failing local checks or a stale success. Verify the queue result;
   being enqueued is not being merged.
6. Report the PR URL, outcome, validated head, local and hosted evidence, and
   any declined threads or blockers. Leave the primary checkout untouched.
