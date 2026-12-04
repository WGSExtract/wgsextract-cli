---
name: ci-pr-autopilot
description: Use when the user wants an autonomous PR babysitter to monitor CI and review feedback, make safe fixes, push follow-up commits, resolve handled threads, rerun checks, and merge only when clean.
---

# CI PR Autopilot

Follow the repository's [PR babysitting and collaborator policies](../../../AGENTS.md#babysitting-a-pr).
Use the [readiness and certification runbook](../../../docs/ci_routing.md#certifying-a-pr)
for exact-head gates, local checks and hosted fallback.

1. Verify the target, owner, worktree status and remote head. Work only in
   the PR's dedicated worktree. Preserve unrelated edits and use the repo's
   documented commit identity. Never change global Git config or use force,
   admin override, or branch protection bypass.
2. Read PR state, checks and review threads. Fix valid feedback and proven CI
   failures in one scoped, locally validated batch. Stop for out-of-scope
   design decisions, unavailable credentials or persistent infrastructure failures.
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
