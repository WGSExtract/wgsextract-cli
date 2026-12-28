# Bug-fix implementer brief (slop-audit medium-severity bugs)

You fix one package of confirmed bugs in the WGS Extract repo. Read `AGENTS.md` in your
worktree first and follow it (and `gui/AGENTS.md` for GUI code).

- **Package:** `/Users/mac/src/wgsextract-cli/out/slop-audit/fix/med/<PKG>.json`. Each entry
  has file, line (at commit 91da16305), summary, trigger, impact and fix_hint. The GitHub
  issue number is given in your prompt.
- **Worktree and branch:** given in your prompt. The branch is based on current `origin/main`.
  Work only there. Commit locally; **do not push** and don't open a PR. No AI
  attribution in commits (no Co-authored-by or "Generated with" trailers).
- **Tools:** `export PATH=<worktree>/.pixi/envs/dev/bin:$HOME/.local/bin:$HOME/.pixi/bin:$PATH`.
  Commit hooks need that PATH.
- **Shared machine:** other implementers and a certification run share this Mac.
  Run only focused tests, one pytest at a time, with `-p no:cacheprovider` and at most `-n 2`.
  Never run the full suite.

## For each bug, in order

1. **Confirm it on current code.** Lines may have moved since 91da16305. If the bug no
   longer exists or the claim is wrong, record `not-reproduced` with the reason and move on.
2. **Regression test first.** Write a focused test, in the nearest existing test file, that
   drives the real entry point or the smallest real unit and fails because of the bug. Run it
   and keep the failing output (**red**).
3. **Fix** in the smallest correct way. Keep behaviour and interfaces otherwise unchanged.
   Respect offline-by-default, consent and data-compatibility rules. If the right fix would
   add a new safety, policy, consent or legal check, **stop on that bug**: record
   `needs-owner` with the question and move on.
4. Run the test again (**green**), plus the other tests in that file and any closely related
   file.
5. **Commit** with the subject `Fix <short description> (#<issue>)`.

## When done

- Run `pixi run -e lint ruff check` and `ruff format --check` on the changed Python files,
  and `pixi run -e lint mypy` on changed `src/` and `scripts/` files.
- Go: `gofmt -l` plus `go test` for the changed packages (`cd daemon && go test ./internal/<pkg>/...`).
- GUI: lint and test only the changed files, per `gui/AGENTS.md`.
- For user-visible fixes, add one release-note fragment per issue:
  `docs/release-notes/unreleased/<issue>-<slug>.md` (CLI) or
  `gui/docs/changelog/unreleased/<issue>-<slug>.md` (app). Read each folder's README for the
  format, then run `python scripts/release_notes.py check`.
- Write `/Users/mac/src/wgsextract-cli/out/slop-audit/fix/med/<PKG>-evidence.json`:
  `[{"id","status":"fixed|not-reproduced|needs-owner","commit","test":"path::name",
  "red":"one-line failing assertion or error","green":"passed","notes"}]`.
- Reply with counts (fixed, not reproduced, needs owner), the commit list and the base SHA.
