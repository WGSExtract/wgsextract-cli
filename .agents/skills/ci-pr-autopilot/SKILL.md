---
name: ci-pr-autopilot
description: Use when the user wants an autonomous PR babysitter to monitor CI and review feedback, make safe fixes, push follow-up commits, resolve handled threads, rerun checks, and merge only when clean.
---

# CI PR Autopilot

Follow the root [supervisor and issue queue rules](../../../AGENTS.md#supervisor-model-and-issue-queue);
the [collaborator policy](../../../AGENTS.md#collaborator-prs) takes precedence.
Use the [readiness and certification runbook](../../../docs/ci_routing.md#certifying-a-pr)
for exact-head gates, local checks and hosted fallback.

1. Verify the target, owner, worktree status and remote head. Work only in
   the PR's dedicated worktree and preserve unrelated edits. Use `.dev_id` if
   present; otherwise match the authenticated `gh` account (`gh api user --jq .login`)
   to the PR owner, subject to the root PR ownership rule and its exceptions.
   Set identity per commit with `git -c user.name=… -c user.email=… commit`.
   Never amend pushed commits, delete branches, change repository settings or
   global Git configuration, force-push, skip hooks, use admin override, or
   bypass branch protection or the merge queue.
2. Read PR state, checks and all open review threads. Notify the PR owner of
   new threads and handle them within one hour or hand off explicitly. Fix
   valid feedback and proven failures, including faults in CI itself. Fix or
   decline all findings in one locally validated batch push per review round.
   Stop for out-of-scope design decisions, unavailable credentials or
   persistent infrastructure failures. Follow the
   [delegated regression exemption procedure](../../../docs/ci_routing.md#bugfix-redgreen-check-2290-2607):
   the owner or an owner-account agent may apply or remove `no-regression-test`
   without individual owner sign-off after documented good-faith best effort.
   Before applying it, record concrete attempts, why no meaningful red is
   available, alternate validation and limitations in the PR body. Separate
   testable bugs; do not waive failures or use cost alone as the reason. Keep
   all remaining gates and rerun all checks after exemption metadata changes.
3. Use GitHub GraphQL for thread IDs and resolution. Resolve each handled thread
   only after its fix is on the remote head or you have posted a direct
   `(AI): Reason: <concise factual explanation>` reply declining the change.
4. Never push to an enqueued PR; dequeue it first with
   `gh pr merge PR --disable-auto` to avoid invalidating the rest of the queue.
   Return to draft before pushing a SHA-changing fix or refresh. For a suspected
   flake or lost runner on the same SHA, rerun only failed jobs
   (`gh run rerun RUN --failed`). Refresh only for conflicts or changes in the
   same area on main (for example, generated files or the help budget), not
   because the PR is merely BEHIND. Auto-merge never enqueues a DIRTY PR. For
   `auto-merge-blocked`, merge main, resolve the conflicts and push.
5. If the user asked to keep drafts, stop after the draft handoff. Only a
   draft this skill opened may proceed without separate readiness authorization.
   Settle exact-head review before certification and
   [ready admission](../../../docs/ci_routing.md#ready-admission), then confirm
   the new ready run is visible. Hand off CI waits with
   `python scripts/agent_handoff_wait.py` and end the turn; never watch a run or
   check list yourself ([agent handoffs](../../../docs/developer_setup.md#agent-handoffs)).
   A supervisor running this skill launches the printed command instead.
6. Before enqueueing, recheck head, checks, latest reviews, required approvals
   and mergeability. Do not enqueue while any material review thread is
   unresolved. Never proceed with a dirty worktree, failing local checks or a
   stale success. Every check must pass or
   be validly skipped by routing, selection or certification, including the
   selected macOS, Windows and ARM64 jobs feeding `required`. On the current
   head after its latest ready transition, this check must pass:

   ```sh
   gh pr checks "$PR" --json bucket,name,workflow,link | python scripts/pr_checks_ready.py --pr "$PR"
   ```

   Draft checks do not qualify. Verify reviews and mergeability separately.
   Enqueue with `gh pr merge PR --squash --auto --match-head-commit SHA`; never
   merge directly or bypass the queue. The queue tests the smaller `required`
   set against latest main, not the PR-only readiness gate. If it drops the
   PR, fix or rerun the failure and enqueue again. Verify the queue result.
7. Report the PR URL, outcome, validated head, local and hosted evidence, and
   any declined threads or blockers. Leave the primary checkout untouched.
