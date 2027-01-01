# CI routing and cache budget

PR area checks diffs the PR's **base...head**, not just the latest commit.
`--no-renames` includes deletions and both sides of moves. Unknown paths run
the full CLI matrix; mixed PRs run the union of their areas.

When moving modules, audit workflow `paths` filters as well as the import graph
and ownership/review path lists. The remote-resource/real-chip concordance
workflow covers `commands/microarray/**`, the
remaining flat `core/microarray_*.py` modules, and `core/microarray/**`;
Markdown exclusions still apply.

Remote-resource URL probes compare the resolved inventories at the PR's base
and head (including composed URLs and version changes), checking only added
URLs or changed mirror SHA-256/size pins. Code-only changes probe no unrelated
upstream hosts. Real-chip concordance retains its repository-hosted PR fixtures.
PRs changing `core/annotation_resources.py` also run the live SpliceAI format
and known-score tests. PRs changing `core/gene_lists.*` or the
`assets/report/gene_lists.*` manifests run the live gene-list download/pin tests;
changes to their corresponding live test modules select those tests too.
These behavioral checks are separate from URL probes: an unchanged URL does
not excuse validating a changed parser or resource contract.
Nightly runs check all upstream URLs (including restricted resources and
reference-genome alternatives), every mirror URL, and GitHub's published asset
SHA-256/size against the checked-in manifest. They also run the live format,
SpliceAI-score and gene-list checks. Byte-level verification runs at publication
and on every mirror download, not by downloading ~1 TB each night.
See [download mirrors and source rights](resource-mirrors.md) for the audit,
restricted-resource policy and manual publication/activation procedure.

The `changes` job also runs `scripts/output_contracts.py check --base <base>`
with the full history it already fetched: about a second, no extra runner.
It compares the merged tree's output schemas with the previous release's
pinned contract baseline as it is on the base, so a PR cannot edit a baseline
to hide a removed stable field ([output contracts](output-contracts.md)).

Drafts run **no validation runner jobs**, including documentation and secret checks.
The API-only collaborator Copilot-review requester is the deliberate exception:
it can request a draft review on `opened`, skips the readiness request when
Copilot already reviewed the head, and never checks out or executes PR
code. Collaborators can also request one on a later draft head with a
[`/copilot-review` comment](#fast-path-for-collaborators). The default-branch ruleset also reviews owner drafts when they are opened,
but not later pushes; agents request a fresh draft review after pushing
(`gh pr edit N --add-reviewer @copilot`) and handle its threads before
readiness (#1281). Trivial site/docs PRs need one review, not both a separate
independent review and Copilot. Readiness remains the point where validation
starts, so draft review rounds no longer rerun the matrix.
Before `gh pr ready`, run `pixi run lint`, the routing/workflow-policy tests,
relevant product tests and type checks, documentation freshness checks if docs
changed, and `pixi run pre-commit run gitleaks --all-files` locally. The former
draft product subset was `test_microarray_vendor_formats.py` and
`test_table_writer.py`; use relevant tests rather than relying on remote draft
validation. `ready_for_review` recomputes the complete diff and runs the same
area-selected checks as a ready PR push.

GitHub Actions has no workflow-level `if`. Job-level draft conditions are
evaluated before runner allocation (and before expanding a matrix); reusable
workflow callers have the same gate. Skipped workflow records may appear, but
use no runner. Every PR workflow includes `ready_for_review`.
The shared `os_tests.yml` suite also gates its matrix job on the inherited
draft payload, in addition to the PR area's gates on its OS callers.
Workflows with cancelling concurrency retain a runner-free `converted_to_draft`
event in the same concurrency group to cancel in-flight ready runs.

Draft-payload events other than `converted_to_draft` use a separate `-draft`
concurrency group. GitHub may deliver a draft `synchronize` event after
`ready_for_review`; its skipped jobs must not cancel the full ready run.
This isolation applies to every PR workflow with cancelling concurrency, not
just area routing. Ready pushes still supersede earlier ready runs, and
`converted_to_draft` deliberately enters the ready group to stop active work.
Draft summaries also use a different check name from `required`: GitHub accepts
skipped checks as passing, so a delayed draft suite must not satisfy the ready
run's merge requirement while its selected checks are still pending.
Workflows triggered directly by `pull_request` key these groups on the PR number.
Their non-PR invocations use a unique run ID and never cancel each other.
No live-state lookup runner is needed: drafts still allocate zero validation
runners, and readiness always retains its own full run.

Run `pixi run validate-actions` for the workflow and composite action policy.
Workflows declare top-level `permissions` and a `timeout-minutes` on every
job that runs directly. Checkout must set `persist-credentials: false`;
the few checkouts that need to push are named in the policy and document
why they retain credentials on the input line. Pin Docker actions by image
digest and repository actions by commit SHA with a version comment.
Use non-cancelling queues for expensive manual builds and mirrors; a second
dispatch with the same concurrency key should not interrupt work already running.
PR policy, docs tests, and source checks use the lightweight `ci-policy`
environment from `pixi.lock`, not ad hoc pip installs.
Ubuntu CI on `main` seeds the `ci-policy` cache with both `lint` and
`ci-policy` for fast PR checks and keeps the separate `lint` cache for its
other readers. PR jobs only restore these caches.

Test dependencies take precedence over area exclusions. The router scans the
root test suite's imports, path literals, composed pathlib paths and directory
globs without executing tests. Inputs read only by the lightweight docs modules
select that pytest job; other referenced inputs select their affected test files.
The map is deliberately conservative, including some fixture-data literals.
Product Python changes, including native and GUI/site Python, select CLI pytest
and explicit changed-file lint. Known docs/CI generator scripts and lightweight
test modules select their own checks instead of the full CLI matrix.
CLI Python retains root Ruff/format rules and
the existing strict CLI mypy gate; GUI Python retains its own compile gate and
adds fatal-error Ruff checks without imposing unrelated root formatting.

### macOS PR pytest routing

Owner direction (2026-12-28): portable PR changes no longer repeat pytest on
hosted macOS. `scripts/ci_macos_routes.py` retains that lane for macOS native or
packaging paths, source files with platform-gated code, and dependency-selected
Mac-only tests, including exFAT fixtures and MPS/Apple Silicon code. Objective-C++,
Metal and Swift files always retain macOS; C++ and CMake/patch inputs are scanned
for platform branches. Native `*_source.h.in` templates always retain macOS.
The decision uses the affected selection **before** fast-tier
expansion, shared by routing, certification and capacity forecasting. An `all`
fallback scans only proven dependents for native tests, not the whole fast tier.
The base-to-head diff also detects removed platform branches;
unreadable source or diff evidence keeps the lane. Shared-input `all` fallbacks
alone do not select macOS. Workflow/native-supervisor smoke remains routed.
The capacity forecast treats removed non-Markdown files as relevant even when
they still exist in the operator checkout.

The router emits `macos_tests=[]` for a portable change. The existing caller
skips that lane before allocation; ready-gate and `required` still require
successful routing and every selected check. No job or shard is added on any
OS. The existing main nightly macOS workflow retains the full suite; merge-group
guards and release-only builds are unchanged. Exact-head Mac test certificates
continue to satisfy a selected lane, independently of per-build certificates.

## Weekly CI reports

`ci_weekly_reports.yml` routes its Monday UTC schedules separately. At 05:31,
the CI efficiency report reads CI and PR metadata and posts one comment to
the development efficiency tracking issue (#764). At 06:43, the test-usefulness
review measures JUnit evidence and publishes its own issue. Only the publisher
jobs can write issues, and neither can run if its measurement fails. The
usefulness schedule retains its non-cancelling `weekly-test-usefulness` group;
efficiency runs are independent.

### Test-usefulness review

The Monday workflow reads existing hosted PR, merge-queue and nightly JUnit
artifacts from the previous completed UTC week. It does not rerun or edit
tests. It updates or reopens one bot-owned `efficiency` issue and attaches a JSON file
with pass/fail/skip counts, cumulative and median test time, and source
change dates. Missing or overwritten artifacts, fork runs and tests removed
from the current checkout limit the sample. The report samples at most 40
pre-merge artifacts per OS and stage,
prioritizing failed runs and comparisons at the same SHA, and reports what
it left out. It includes all available scheduled nightly JUnit artifacts.
Times are summed JUnit durations, not saved runner wall time.
The review retries transient download errors within a shared time limit and
reads JUnit before optional coverage maps. It warns in the issue and records
artifacts it could not download, artifacts above its ZIP size limits, and ZIPs
with duplicate report members in the JSON.
If artifacts were skipped and no JUnit reports remain, it
fails rather than publishing an empty sample. Other integrity errors, such as
digest mismatches, still fail the review.

- **Move to nightly** needs a test function still present in the checkout,
  no recorded failures, at least 15 pre-merge
  passes across five runs, and at least 120 seconds on OS/suite combinations
  where the same case also passed at night.
- **Possible flakes** failed before passing at the same tested SHA, stage,
  OS and suite. Tool or runner failures can also produce this signal.
  PR comparisons are separate: the same PR head can run against a
  different base, so it does not establish an unchanged checkout.
- **Merge or delete** suggestions use same-scope test bodies with the same
  signatures and marks, at least five shared passing runs and no observed
  failures. Identical bodies are deletion candidates; a one-literal
  difference suggests parametrization. Check intent and fixtures first.

Source dates come from the newest available Linux nightly coverage map from
the last seven days and the main branch's Git history. The map attributes executed
source files to **test modules**, not to individual cases. A missing
attribution is unknown, not evidence that the test covers nothing.

### Test-suite growth budget

Hosted Ubuntu ready runs summarize regular pytest JUnit once, combining shards
where needed. This is advisory and adds no test runs, artifact downloads or
required checks. Fully certified or cache-skipped tests have no new timing
evidence. Optional E2E JUnit, other platforms and GUI/native jobs are not part of
this budget. The weekly review compares actual totals from the newest usable
full Ubuntu nightly in its window, or reports that none was available. It
checks unsharded JUnit against the archived scope, excluding remote-only modules.

The budget counts JUnit cases (including skips and parametrizations) and sums
case seconds, not parallel wall time. Each module belongs to the first matching
selector bucket: CI policy, docs & CLI reference, optional-tool modules,
nightly fallback exclusions, CLI integration, or regular CLI. The full suite
has its own target. The initial [baseline](../scripts/ci_test_budget_baseline.json)
comes from [Ubuntu nightly 45876381962](https://github.com/WGSExtract/wgsextract-cli/actions/runs/45876381962).
Runtime targets add 15% (at least 10 seconds) and count targets add 10%, rounded up
to a multiple of five.

Ready estimates retain baseline costs for unmeasured modules still in the tree
and substitute measurements for modules that ran. Changes to which cases skip cannot
earn speedup credit; the candidate check ignores timing changes for these
modules. Missing or invalid timings make the receipt unusable. The summary
marks candidate regressions only when an area grows
to more than 125% of its runtime budget and the full-suite projection also grows.
Count-only overruns are advisory. Treat estimates as a cue to inspect fixtures
and execution scope, not proof of a slowdown. Before making the signal blocking,
validate it on comparable runs, especially the noisy CI-policy bucket. Prefer
shared fixtures or parametrization that actually reduces cost; the separate
`test-smells` lint still checks how tests are written.

To propose a rebaseline, download the intact `tests-ubuntu-all` artifact from
an existing successful, unsharded **full** Ubuntu nightly, then run:

```sh
gh run download RUN_ID -n tests-ubuntu-all -D out/budget-nightly
python -m scripts.ci_test_budget --nightly-artifact out/budget-nightly \
  --calibrate-run RUN_ID
```

Review the resulting module and target diff; do not rebaseline just to clear an
individual PR's overrun.

## PR check routing

On a ready PR, the four OS test lanes and optional-tool tests wait for the
same run's selected static checks: changed-file lint and test smells, Ubuntu
lint and type checks, CI policy, documentation freshness and Pages checks.
The router can skip checks that don't apply. A failure or cancellation stops
the test lanes from starting and fails `required` through the summary jobs.
Rerunning failed jobs also reevaluates their dependent lanes on that same SHA.
If a static check needs a code fix, expect to see test failures only after
fixing it. Merge groups still run Ubuntu lint and queue smoke independently;
they don't run the PR test matrix.

| PR changes | Checks selected (in addition to routing and the secret scan) | Estimated runner-minutes/push |
|---|---|---|
| Any draft PR | No validation; API-only review request for eligible collaborators | 0 validation minutes |
| Hand-written Markdown, including `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, native READMEs | [Repository guards](#repository-guards) in the cheap docs lane, plus site-source validation if a site source changes | 1–2 (previously ~125) |
| Generated API/command reference only | Its freshness check in the cheap docs lane | 1–3 |
| CLI source/tests | Affected test files on Ubuntu and Windows; macOS only for platform-specific changes (see below), plus Linux ARM64 for platform-relevant edits, proven moves or broad fallback (fast tier for broad fallback; full ARM64 runs nightly), input-selected freshness, CodeQL | Exact-head certification can replace hosted tests |
| `.github/**`, `scripts/ci_*.py` | actionlint and CI policy/routing/readiness; one-OS smoke for changed matrix workflow | Small checks, not the full CLI matrix |
| Installer, packaging, Pixi lock/manifest, CLI entry points | Affected OS suites include setup and bundle checks; Install Lab is release-only | Depends on graph reachability |
| `pyproject.toml`, package build hooks (`scripts/build_package_artifacts.py`, `scripts/gen_server_openapi.py`, `scripts/package_smoke.py`), console entry point (`src/wgsextract_cli/main.py`), reached modules, or deleted/moved `src/wgsextract_cli/` or `scripts/` `.py` files | `package-smoke` job (`pixi run -e dev --no-install package-smoke`) on `ubuntu-latest` for ready PRs and routed merge groups (skipped on drafts), gated by `required` | ~1 warm (39–49 s); slower on `pixi.lock` cache miss |
| Native source only | CLI help smoke and affected test files; release-only native builds are deferred | <1 for CLI help smoke plus affected tests |
| Site Markdown only | Site-source validation, plus command freshness for generated CLI cards | <1–3 |
| Site code/assets or `gui/mockups/` | Pages checks plus pytest for referenced inputs | Usually 1–3; non-light test inputs select the matrix |
| App source | Applicable GUI CI and GUI developer setup, plus repository guards in the docs lane; installer/distribution checks are release-only | Depends on the app area |
| GUI string catalogues | GUI catalogue and translation lint, Classic and New UI tests, Linux New UI browser tests; English changes also get terminology and Pages source checks | No clean-machine GUI developer setup matrix |
| Ready PR closing a `bug`-labelled issue | `bugfix-red-green` on `ubuntu-latest`, gated by `required`; changed Python, New UI, desktop app, Go daemon or tool test targets must pass on head and at least one must fail on the parent | ~1 warm for Python replay; longer when New UI install/Chromium runs; no replay on drafts, exemptions or groups |

The `.github/**` lint lane also runs locked, offline zizmor; justify audit-specific inline ignores with a reason, and keep shared exceptions in `.github/zizmor.yml`.

`package-smoke` runs in the locked `dev` Pixi environment because `dev` is the
only locked environment that provides `uv`. On hosted `ubuntu-latest` (warm
`cli`-scope cache, measured from `cli_smoke.yml` runs `48004191397`,
`47529980678` and `47296566748`), `setup-pixi` took 18–24 s and `package-smoke`
took 16–19 s (39–49 s total; 21 s locally for `package-smoke`), while a
`pixi.lock` cache miss pays a cold `dev` install and PyPI resolution. Because
the build-hook and `main.py` import closure reaches ~99% of
`src/wgsextract_cli/` modules, routing frequency tracks CLI source changes:
35/100 (35%) and 91/200 (45.5%) of recent first-parent `main` commits, plus
routed merge groups, while skipping docs, GUI, native and unrelated script
changes.

The experimental Clair3 ONNX smoke runs separately on `windows-latest` for
changes to its runtime, fixture, workflow or Pixi dependencies, or by manual
dispatch. It uses synthetic tensors and does not fetch model weights.

For GLIMPSE2 pull requests, the `changes` job routes Windows packaging inputs
to `build` and ARM64 recipe inputs to `build-arm64`. Both jobs use the upstream
pins in `packaging/windows/upstream.yaml`. Changes to those pins, the workflow,
the shared setup-pixi, compiler-cache or apt-install actions, or the HG002
imputation fixture select both jobs. The macOS capacity forecast uses the
ARM64 route. Manual runs still build the chosen target.

These are estimates from the pre-routing workflow medians, not billing claims.
Native build/package time depends on architecture and CUDA compilation; routing
does not promise to make those builds faster. The overall 40% weekly reduction
depends on the proportion of docs/site/native PR pushes and must be measured
after deployment.

### PR metadata

The local `commit-msg` hook rejects AI credits and session links without
rewriting messages or removing human co-authors. In CI, the `changes` job
checks the title, body, and branch commit messages of PRs from the agent
account (`theontho`) in one paginated request.
Collaborators and bots are exempt. Agent PR bodies start with `(AI):` and
start a line with `Fixes #N`, `Closes #N`, `Resolves #N`, `Refs #N`, or
`Part of #N`. The reference may follow `(AI):` on the first line and may
have descriptive text after it. Only maintainers should apply
`human-authored` to human-written PRs: it skips formatting checks, not
attribution. Release fragments use their separate validator. Before opening
a PR, `python -m scripts.ci_pr_metadata pr-body BODY --title TITLE --base
origin/main` applies the same title, body and branch-commit checks locally.

The squash default is **PR title and description**, but GitHub can append
trailers from branch commits under a `---------` separator. Metadata edits
do not restart the ready matrix. The merge group checks the whole queued
squash for attribution, not the current PR description, and does not
recheck the PR-only prefix or issue line. Its API lookup identifies the
author, with up to three attempts before failing closed. Neither path
adds a checkout or allows a certificate bypass.

#### Cleaning legacy agent commits

Remove AI trailers from all branch commits before marking an existing
agent draft ready, including #2085 (SSD working copies), #2057 (native
Windows qualification), and #2009 (standalone desktop UI). Editing the PR
body alone does not remove trailers from the squash. On your own draft
branch, back it up and reword the affected commits with `git rebase -i`.
For a branch with many affected messages, use the filter from an updated
main checkout; substitute its absolute path below:

```sh
git filter-branch --msg-filter \
  'python3 "/path/to/main/scripts/ci_pr_metadata.py" strip-attribution' \
  -- origin/main..HEAD
```

The filter removes only lines recognized by the attribution checker,
preserving human co-authors. Review the rewritten messages and obtain
owner approval before a lease-protected push. Never rewrite another
contributor's branch.

### Bugfix red→green check (#2290, #2607)

Ready PRs closing a `bug`-labelled issue in this repository must add or change a
supported test (pytest under `tests/`, a New UI unit/browser test directly
under `gui/next/tests/`, a desktop app `*.test.mjs` test directly under
`gui/app/tests/`, or a Go daemon `Test…` function in `daemon/**/*_test.go`) that
**fails** on the parent and **passes** on the PR
head, or have a documented exemption applied by the owner or an owner-account
agent under the procedure below. This hosted check contributes to both
`ready-gate` and `required`. A head-only writer certificate cannot substitute for
it.

- **Detection:** `changes` reads the current PR body and manually linked
  closing issues from the read-only GitHub API, not the event snapshot. It
  also looks up closing references in the body (`Fixes`, `Closes`, `Resolves`,
  etc. followed by `#N`, same-repo `owner/repo#N`, or a same-repo issue URL).
  Non-closing references such as `Part of #N` and `Refs #N`, cross-repository
  references, fenced/inline code and HTML comments do not trigger replay.
  There are no issue requests if neither source closes an issue in this
  repository. A PR reference or a confirmed issue without the `bug` label is not
  a bug. Failed lookups (including 404/410, which cannot prove that a target
  is not a bug), malformed metadata and missing routing evidence block
  `required` rather than letting the job skip silently.
- **Replay:** in CI the parent is the merge commit's first parent (the base
  tip used to build the PR merge tree), not the tip of a queued stack.
  Locally, `verify --base origin/main` uses the merge-base of `--base` and
  `--head`. Preflight selects changed Python targets under `tests/`, changed
  New UI targets (`*.test.*` and `*.browser.mjs`) directly under
  `gui/next/tests/`, and changed desktop app targets (`*.test.mjs`, matching
  `gui/app/scripts/run-node-tests.mjs`) directly under `gui/app/tests/` (up to
  50 targets per suite) and Go daemon `*_test.go` files, so CI skips Pixi setup for New UI-only fixes, enables
  Pixi for Python, `gui/app` or Go targets (because `gui/app` builds generate
  server transport contracts with CLI Python, and Go daemon tests start the
  CLI), skips Node/GUI and Go setup for Python-only fixes, and restores the Chromium cache only when a
  `.browser.mjs` file changes.
  - **Python (`tests/`):** AST diff hunks map changes to pytest targets.
    Executable module-level changes can select a whole module; imports,
    comments and docstrings alone don't. A changed helper under `tests/` can
    select its test consumers (up to five modules).
  - **New UI (`gui/next/tests/`):** the runner resolves static top-level
    `node:test` declarations (`test`, `test.skip`, `test.todo`, `test.only`)
    whose title is a string literal or no-substitution template literal. Case
    matching pairs retained cases in their original file first, then matches
    unmatched additions one-to-one against unmatched removals across all
    affected New UI test files (including deleted and renamed files) using
    type-erased, AST-normalized executable bodies and options, so file renames,
    cross-file case moves, outer or literal nested `t.test(...)` title-only
    edits, TypeScript type-only edits, quote-style changes, comments and
    formatting trivia do not qualify an unchanged case. When an executable edit
    qualifies, runtime matching uses the head title and call site, and
    `.browser.mjs` suites filter to those changed top-level titles with
    `--test-name-pattern`. A real test-code assertion failure inside a nested
    `t.test(...)` subtest preserves structured ancestry (each enclosing title
    and declaration `line:column`), failing closed on ambiguous duplicate
    invocations, so that exact failing descendant must pass on head. Descendant
    results under any skipped or `todo` ancestor are invalidated on that side;
    hook, setup, preview and import errors as well as Node or Playwright
    timeouts (including errors wrapped in a `cause` chain) do not count, while
    typed `ERR_ASSERTION` failures remain assertion failures even if their diff
    text mentions a timeout. Like the Python gate, New UI replay assumes a
    non-adversarial threat model: it guards against accidental non-reproducing
    tests and leaves adversarial code to review, without JavaScript alias or
    reassignment dataflow analysis. Each replay tree installs its own locked
    `gui/next` dependencies (plus locked `gui/app` dependencies when
    `web-path-picker.browser.mjs` changes).
  - **Desktop app (`gui/app/tests/*.test.mjs`):** shares the same static
    top-level `node:test` AST case diffing (loaded from the trusted parent's
    `gui/next` TypeScript 5 parser before running any head build), installs
    locked `gui/app` dependencies and runs `npm run build` in disposable head
    and parent worktrees, filters edited/added cases with
    `--test-name-pattern`, and isolates `LOCALAPPDATA`/`XDG_DATA_HOME`.
    Desktop app and New UI unit replay use the head's Node runtime flags on
    both sides, from the normal runners' `gui/app/scripts/node-test-runtime.json`.
  - **Go daemon (`daemon/**/*_test.go`, #3047):** runs only when the Python and
    GUI tests ran normally without giving a red. It never runs after one of them
    fails on head, or after their parent run crashes or times out. `scripts/ci_bugfix_go_cases.go` picks the added or edited `Test…`
    functions by comparing tokens, so comments, formatting, renames and moves
    within a package don't count. Editing or removing an existing helper, type,
    variable or constant selects every test in that file. Each package runs with
    `go test -json` in disposable head and parent worktrees. `testdata/` and the
    test-only `daemon/internal/testhome` package are replayed with the tests, so
    a change in them can't pass for the fix. A red needs a test, or its failing
    subtest, that failed on the parent and passes on head, in a test binary that
    ran to the end. If a build error, a timeout, `os.Exit` or any panic stops the
    binary, no failure in that package counts. To prove a panic fix, recover the
    panic in the test and report it with `t.Fatal`. A test that calls a name the fix adds stops its whole package from
    building on the parent, so test through an existing function. Files that
    don't build on Linux (for example `_windows_test.go`) can't supply a red.
  - **Tool tests (#3047):** `test_*.py` files in `gui/tools/tests/`,
    `gui/tools/localization/tests/`, `gui/tools/packaging/tests/`,
    `gui/tests/wgsextract/` and `packaging/windows-arm64/tests/`. They run last,
    under the same conditions as the Go tests, and also never after the Go run
    fails on head, crashes or times out. Added or edited tests run with pytest in
    disposable head and parent worktrees. Everything in these folders is replayed
    with them, so changed test data can't pass for the fix. Stricter than under
    `tests/`: a red needs a failed assertion (`assert`, `self.assert…`,
    `self.fail` or `pytest.raises`) made by the test function or a helper in its
    folder, in a run that reached its end. Assertions in setup, teardown or
    product code and any other exception, such as an `AttributeError` for a name
    the fix adds, don't count, and neither does a test that also failed that way.
    To prove a crash fix, catch the exception
    in the test and report it with `self.fail`. Python tests in other folders
    aren't replayed, because they need tools this job doesn't install.
  After running the selected tests on head, the job overlays head's `tests/`,
  `gui/next/tests/` and `gui/app/tests/` changes (plus Go and tool test
  changes for those runs) on a detached parent worktree,
  commits them there so that a test comparing its checkout with `HEAD` sees a
  clean tree on both sides, and reruns the same targets, with a shared 120 s test budget per side (across
  Python, New UI unit, desktop app and New UI browser invocations; dependency
  setup has a separate 180 s timeout per command). Go daemon tests have their
  own 120 s per side, after a compile step under the setup timeout. Tool tests
  also have their own 120 s per side. The job
  times out after 20 minutes.
  Policy code comes from the merge commit's base when it supports the required
  interface. The PR copy only bootstraps the rollout from the advisory base.
- **Stopped pytest runs:** a small pytest plugin
  (`scripts/ci_bugfix_pytest_plugin.py`) records whether every collected test
  finished. If pytest crashes or stops early on the parent, with any exit code,
  the check fails: results from before the stop don't count, and no other test
  suite can replace them.
- **Verdict:** `red-green` requires a passing head run and a matching test
  case that failed on the parent. A collection, import, hook, launch or preview
  error alone does not count, even in the matching module or file. No selected
  tests, all eligible tests passing on both sides, skipped tests without a
  matching red, moved or cosmetically edited GUI cases, and unresolved GUI
  declarations (such as dynamically named top-level tests, `describe`/`it`
  wrappers, or edits outside static top-level `test(...)` calls) do not pass.
  When a fix only edits an unresolved test shape or an unsupported test suite
  (for example Rust/Tauri, native C, shell scripts or Windows installer
  tests), add a qualifying Python, New UI, `gui/app/tests/*.test.mjs`, Go
  daemon or tool regression test or follow the exemption procedure below.
  Test-only, docs-only and native-only fixes with no qualifying regression test,
  as well as timeouts and infrastructure errors without qualifying evidence,
  also block readiness.
- **Exemption:** the repository owner (`theontho`) or an agent acting through
  that owner account may apply or remove the `no-regression-test` PR label
  using good-faith best effort, without individual owner sign-off. This
  delegates judgement, not a waiver of failures or the remaining gates.
  Before applying the label, record in the PR body:
  - Concrete attempts to obtain a supported regression case: commands, targets,
    base/head SHAs and results, with links to the evidence.
  - Why those attempts cannot provide meaningful parent-red/head-green proof;
    include `No-regression-test: <specific reason>` as a non-empty line.
  - Alternate validation performed, its results and the limitations that remain.

  Unsupported harnesses (such as Rust/Tauri or native-only fixes), dynamic tests
  that cannot be expressed as supported cases, unsupported runners or otherwise
  untestable fixes can justify an exemption after that effort. They are not
  automatic exemptions: first try a meaningful supported regression case.
  For a coverage-only change, tests may pass on both parent and head because
  the behaviour is already correct. Record that green/green result and why
  there is no remaining product defect to reproduce; do not manufacture a red
  by breaking correct behaviour or asserting implementation details. Added
  coverage is alternate validation, not red/green proof.
  Cost or inconvenience alone is not a reason. Do not use an exemption to
  dismiss a failing head test, crash, timeout, infrastructure error or other
  unresolved failure; fix or investigate the failure rather than labelling it
  away. Keep an exempt change in a separate PR from testable bug fixes because
  the label is PR-wide. All remaining checks, reviews, exact-head certification
  and merged-tree guards still apply.
  Hosted enforcement is unchanged: the check verifies that the most recent
  application of the label in the PR's issue event history was by `theontho`.
  GitHub cannot distinguish the human owner from an agent using that account.
  A reason alone does not exempt a PR. A label without a valid reason or
  owner-account application fails; another account does not gain this authority.
- **Metadata edits:** `required` re-reads the live policy before passing and
  rejects changes to the bug issue set, exemption state or reason since
  routing. Body and label edits do not automatically start a new matrix. After
  editing closing references, granting/revoking an exemption, or changing an
  issue's `bug` label, re-run **all checks** before enqueueing, even on the
  same head.
- **Merge queue:** the all-green queue checks each entry; `changes` reads both
  that entry's queued squash message (title and body) and the live PR policy,
  so a closing-reference edit, issue label change or revoked exemption after
  PR readiness cannot turn
  a skipped PR replay into a valid result. A queued bug fix needs a current
  owner exemption or a successful strict replay in its exact-head ready PR
  run. Missing, skipped, advisory and failed replay evidence block the queue.
  There is no queue replay: a stacked merge group has no single parent
  representing the bug before an individual PR. The queue's independent
  `required` verdict still runs the routed merged-tree guards, without
  accepting PR results or writer certificates in their place.

Check a branch locally with:

```sh
pixi run -e dev python -m scripts.ci_bugfix_red_green verify --base origin/main --head HEAD
```

## Coverage

### Cheap optional-tool integrations (#1199)

`optional_tools.yml` runs exactly one Ubuntu x64 job for selected contamination,
FreeBayes, LongTR, modkit and ExpansionHunter-dependent tests. The PR router intersects the known
affected test files with these suites; an uncertain fallback alone does not
allocate an optional-tool runner. Changes to this workflow, its PR caller/router,
runner, Ubuntu CI or the shared Pixi setup also select the integrations.
Drafts and merge groups do not run this lane. Nightly and release Ubuntu run all
five suites. Manual dispatch of `optional_tools.yml` validates just
this small lane on a branch.
Before the new workflow reaches main, dispatch the existing `ubuntu_ci.yml`
with `optional-tools-only=true` on the branch instead. This explicit manual
override skips its normal jobs; default dispatches, PRs and schedules
retain their existing coverage.

The pinned Pixi action restores `dev` from the shared Linux CLI cache, then
restores the five tool environments (`verifybamid2 freebayes longtr modkit expansionhunter`)
from the separate lockfile-keyed `optional-tools` archive. Only `main` saves the
tool-only archive; all six installs still run against the lockfile. Fixtures are
synthetic: no reference bootstrap, full genome or sample
download is needed. Every selected tool must resolve before pytest; every JUnit
report must contain executed tests and zero skips/errors/failures. With complete
certification, the Linux x64 attestation covers the same no-skips command and
optional environments; regular pytest with skipped tools does not count. This
lane never reuses passed-test hashes.

FreeBayes runs its six caller cases, LongTR its tiny repeat suite, and modkit its
two BAM/CRAM parity cases. ExpansionHunter's prefix-gated hg19 catalog regression
uses its existing fake caller boundary; it is not a real caller qualification.
Other tests keep their existing OS coverage.
Measure hosted setup/test duration in the workflow run rather than assuming a
warm-cache cost. Large Clair3/model-backed native DeepVariant integrations and
real-data suites requiring external inputs remain separate follow-ups, not silent
new downloads.

### Setup checks on PRs and the daily backstop

PR installer checks and the Ubuntu app-bundle command test run only when the
complete diff touches their setup inputs: installers, packaging, GUI files,
Pixi/project manifests, CLI parser/registration, workflow/actions or Install
Lab/bootstrap scripts. Parser/registration inputs remain covered because they
can invalidate the app's bundled command lines.
The bundle check also retains its affected `test_cli_parser.py` trigger:
API wrappers and command-registry dependencies outside `cli/` can change the
bundled command contract even when installer setup is unrelated.
Thus a CLI edit unrelated to setup and the parser contract runs **zero** OS-installer steps
and **zero** Ubuntu app-bundle checks rather than four installer steps and one
app-bundle check. Install Lab and the Tauri installer lifecycle suite are
separate release gates; no PR label schedules them.

The four OS workflows run daily on the latest `main`: Ubuntu at 08:23 UTC,
Windows at 08:41, macOS at 08:47 and Linux ARM64 at 08:53. Each also supports
`workflow_dispatch` for on-demand validation. `nightly_guard.yml` now plans
duration shards for Windows, macOS and opt-in balanced Ubuntu dispatches. A
missing plan falls back to the normal full suite. Scheduled runs never skip
coverage because the SHA previously passed. Ubuntu's default serial, uncached
run still refreshes the passed-test cache and selector observation map;
scheduled failures keep the existing red-main issue and miss attribution.
The queue requires its routed smoke matrix, including Windows for CLI runtime
changes even when PR selection discovers no consumers. It uses the merged tree
and does not reuse passed-test hashes or writer attestations.

### Conservative pure-move PR selection (#1045)

`scripts/ci_moves.py` inspects Git's complete base...head diff with 100% rename
detection. It uses the actual merge base and reads both Git blobs. The cheaper
path requires at least one exact rename and only Python files under
`src/wgsextract_cli/`; every other edit must have an identical AST after removing
`import` and `from` statements. Definitions, values, control flow and docstrings
must remain identical. Entry-point moves, changed assets/tests/configuration,
partial renames, parsing errors and uncertain module mappings retain normal
fail-open selection. Import-only edits without a move retain normal selection.

The narrow set contains tests whose import closure, including conftest/autouse
fixtures, reaches moved modules **or** modules with rewritten imports.
Unsafe importer consumers retain the normal selector's inclusion/fail-open
rules. Remaining old-name imports, deferred literal imports or renamed-away
file readers force normal selection instead of silently omitting consumers.
Whole-source recursive globs are not removed-path references when both sides
of a byte-identical rename remain inside the scan. Their scanner tests and
importing consumers still run; literal removed paths and narrower directory
globs retain the normal-selection fallback.
Before pytest, every selected OS imports the surviving changed modules and
collects the full suite; collection logs are uploaded even on failure. If no
test imports the moved modules, the existing tiny smoke pair still supplies
the runner for import/collection validation. The merge queue never uses this
optimization: full Linux and code-selected Windows remain its safety net,
with only their existing passed-on-main test-cache exclusions.
Writer platform certifications cannot skip these hosted move checks: their
current commands do not yet attest import/full-collection validation.

### Writer self-certification

#### One-time machine / checkout preparation

Use the Pixi version pinned in `.github/actions/setup-pixi/action.yml` (or a
compatible version exposing locked wheel URLs and SHA-256 values). Ensure `pixi`
is on PATH in non-interactive shells too; an unconfigured mise shim is not a
working Pixi installation. Install environments explicitly, just as CI does:

```sh
pixi install --locked -e default -e dev
just certify-setup
```

When it prepares environments beyond `default` and `dev`, setup checks host
prerequisites before downloading wheels; generic-only setup skips them. On Windows, the
certification session (including non-interactive SSH) must resolve Git Bash
(or another native MSYS2/Cygwin bash), not the WSL launcher, and PowerShell
7.x's `pwsh` on PATH. Install/configure these explicitly. The bounded Bash
probe accepts Bash's own `OSTYPE` starting with `msys` or `cygwin`: current
Git for Windows builds can report `cygwin`. It rejects WSL's `linux-gnu` and
unknown values. Host probes close stdin
and capture output in a temporary file rather than pipes, so descendants
retaining output handles cannot extend the launcher's timeout.
Windows PowerShell 5.1 is not a substitute. No tools are installed by preflight.
All native test hosts need the daemon's Go modules cached for offline builds.
With network access explicitly enabled, prepare them using the locked Go:

```sh
cd daemon
pixi run --no-install -e dev go mod download
```

Unset offline `GOPROXY`/`GOSUMDB` overrides for that preparation command. Setup
and native certification (including remote `--prepared-only`) check the cache
using `pixi run --locked --no-install -e dev go list -mod=readonly -deps -test
./...` in `daemon/`, with `GOPROXY=off`, `GONOPROXY=none`, `GOSUMDB=off`,
`GOFLAGS=-mod=readonly`, `GOTOOLCHAIN=local` and `GOWORK=off` (this repository
has no Go workspace). It loads the daemon's source and test dependencies,
not just module metadata. It does not modify the checkout, including `go.mod`
and `go.sum`. The certifier's clean-tree checks also guard the checkout before
and after execution. Go may extract cached archives and perform its normal
maintenance inside its own module cache; the check does not promise cache
immutability. Module and toolchain downloads remain disabled. Missing shell
and Go prerequisites are reported together with repair commands before tests,
including optional-only Linux x64 native tests.

`certify-setup` downloads the exact PyPI wheels in `pixi list --locked`, checks
their lockfile SHA-256, retains them under `out/certify/inputs/wheels/`, and
validates the installed environments against them. It does not install tools,
rebuild dependencies from source, change the lockfile, or publish attestations.
Re-run it after lockfile updates and for each new checkout; Pixi environments
are non-relocatable and editable packages must refer to that checkout.
Already verified downloads are reused; incomplete or incorrect downloads never
replace a verified archive.

For **full Ubuntu/macOS product suites**, install the supplemental environments
needed by the selection (normally `vep-rs` and `delly`; `imputation`,
`pacbio`, `phasing`, and `somalier` for their routed tests), then retain their
wheels too:

```sh
pixi install --locked -e vep-rs
just certify-setup -e default -e dev -e vep-rs --reference
```

Repeated `-e` replaces the default environment list. `--reference` prepares the
pinned bootstrap, liftOver chain and full hs38 FASTA in one host store, then
symlinks `reference` in the checkout to that library. The store defaults to
`out/shared/certification-reference/` **in the primary checkout**. To put it
on another disk, set an absolute path in the primary checkout's
`out/shared/config.toml` before preparing it:

```toml
certification_reference_store = "/data/wgse-certification-reference"
```

Keep the store outside linked worktrees. Reading this optional configuration
requires Python 3.11 or newer; offline cleanup with the default location still
works on Python 3.10. The store keeps separate versions when the pins change.
Setup checks the SHA-256 of the retained release archive, extracted
assets, pinned chain and catalog FASTA once per version. Certification checks
that the verified files and indexes have not changed since then; it neither
downloads nor rehashes unchanged shared data. Treat the linked library as
read-only: use a separate `--ref` directory for experiments that write to it.
If a verified reference or index changed, setup and certification refuse to
reuse it; see [Shared reference recovery](#shared-reference-recovery).
The initial setup can download several GiB; run it under the resource
coordinator on shared hosts.

For a new worktree on an already prepared host, `just certify-setup
--link-reference` links the library offline without preparing wheels. Existing
libraries are not overwritten. Setup and certification use the worktree's
`reference/` by default, ignoring the CLI user's personal configuration.
To reuse the shared library, move an existing worktree `reference/` aside
before linking or run setup from another worktree. Legacy worktree libraries
with a retained per-checkout bootstrap still work, but are checked from
scratch on each certification.
`just certify-setup --link-hs38 /absolute/path/to/hs38.fa.gz`
is an offline way to replace an individual ignored FASTA in a linked checkout:
it checks the full SHA-256, leaves nonmatching files and sidecars alone, and
should be run only while nothing is writing to that path.

A new exact-head `scratch/certify-<sha>` worktree needs its own locked
environments, retained wheels and `reference` link, even when the shared store
validates. Run setup in that exact worktree; use `--link-reference` for an
already verified store or `--reference` to prepare missing shared inputs.
The shared bootstrap archive stays in the store, not in every worktree's
`out/certify/inputs/`. An absent link selects legacy per-checkout validation,
which reports a missing bootstrap archive; repair the link rather than copying
the shared archive into the worktree.

Each checkout still needs its wheel archives. Generic-only and CI-policy-only
certifications do not need reference setup.

#### Shared reference recovery

Each shared reference version records `[st_dev, st_ino, st_size, st_mtime_ns,
st_ctime_ns]` for its verified inputs and hs38 FASTA indexes in
`<store>/<version>/verified.json`.

- **Filesystem device number (`st_dev`) changes across reboots:** filesystems
  such as btrfs subvolumes can assign a different `st_dev` after a reboot.
  When only `st_dev` changed consistently across the store while every file's
  inode, size, mtime and ctime still match the receipt, `just certify` and
  `just certify-setup --link-reference` (as well as `--reference` and
  `--link-hs38`) automatically acquire the version's setup lock, re-verify the
  bootstrap archive, extracted files, liftOver chain and hs38 FASTA against
  their pinned SHA-256 digests, verify the hs38 `.fai` and `.gzi` indexes
  against the verified BGZF FASTA, and rewrite `verified.json`. No manual
  action is needed; if another job already holds the setup lock past the lock
  timeout, retry once it finishes.
- **Out-of-date pins:** when a branch updates the pinned bootstrap, chain or
  hs38 digest, the worktree's `reference` symlink points at an older version
  directory. Run `just certify-setup --reference` (or `just certify-setup
  --link-reference` if another worktree already prepared the new version) to
  point the worktree at the current version.
- **Modified, missing or corrupt inputs (recommended rebuild):** any other
  change—tampered bytes, a changed inode/size/mtime/ctime, an inconsistent
  single-file `st_dev` change, a symlink replacement, or a modified
  `.fai`/`.gzi` index—fails closed. Stop any jobs using the version directory
  named in the error, move that version directory aside (for example,
  `mv out/shared/certification-reference/<hash> out/shared/certification-reference/<hash>.broken`
  in the primary checkout, or under the configured
  `certification_reference_store`), then rerun `just certify-setup --reference`
  (under `agent-coord` on shared hosts) to download and verify a clean copy.
  Remove the moved-aside directory once certification succeeds.
- **Offline re-verification after moving a store to another disk:** if you
  copied an intact version directory to another filesystem (changing inodes as
  well as `st_dev`) and want to re-verify every pinned input and hs38
  `.fai`/`.gzi` index without re-downloading, stop active jobs and run from a
  checkout:

  ```sh
  pixi run --no-install python -c '
  from pathlib import Path
  from scripts.ci_certify_inputs import check_reference_bytes
  from scripts.ci_reference_store import ReferenceStore
  from wgsextract_cli.core.file_lock import exclusive_lock

  store = ReferenceStore.for_checkout(Path.cwd())
  with exclusive_lock(store.version / "setup", timeout=120):
      files = check_reference_bytes(store.library, store.version, shared=True)
      store.record_verified(files)
  '
  ```

  If that check fails, move the version directory aside and rebuild with
  `just certify-setup --reference`.

#### Batch preflight

Each fix pushed after `ready` reruns the whole routed matrix. Before pushing a
batch branch or marking its PR ready, commit and run the local preflight (#2292):

```sh
git fetch origin main
agent-coord run --label "batch preflight" --cores 8 --mem 5G -- \
  just preflight --pr-body out/batch/body.md
```

It compares the commit with its merge base on `origin/main`, using CI's own
routing. The branch need not be pushed. It needs the `dev` Pixi environment and
installs the small `lint` one if missing: CI lints and checks types there,
without pytest, so `pixi run typecheck` can pass on code that CI rejects.
Without `just`, run `pixi run --no-install -e dev python scripts/ci_preflight.py`.
App changes also need the host's Node 22 or later and the installed npm
packages of `gui/app` and `gui/next`.

| Stage | Runs |
|---|---|
| `static` | Routing (including missing `CI_POLICY` markers), Ruff, types, workflow lint and security, settings, machine-path and wording checks, output contracts, release-note fragments, test smells, and the site build when routed |
| `policy` | The routed CI-policy and documentation tests, plus every repository guard, such as the import and fan-out limits |
| `gui` | When GUI CI would start: compile all daemon Go packages, including test files; then run app lint and unit tests. Fixture-only read-set changes also execute the Go library suite; the app unit step already runs both Next fixture consumers. The Tools form check against the CLI's options also runs for any CLI change |
| `browser` | The New UI browser suite, or only its live-daemon test for a daemon-only change, when GUI CI would run it. Needs Chromium: `npx playwright install chromium` in `gui/next` |
| `bugfix` | The red-green replay, for the bugs that `--pr-body` closes or that `--bug N` names |
| `tests` | The remaining tests CI's Ubuntu lane would select. For most batches that is nearly the whole suite |

Every stage runs even after a failure, so one push can fix everything found.
Policy failures appear within a few minutes; use `--skip tests` to stop there.
Logs and `summary.txt` go to `out/preflight/<commit>/`. The exit code is 1 when
a check failed and 2 when none failed but a routed check could not run here,
with the command that would fix it. `--list` prints the plan.

The preflight publishes no evidence and replaces no hosted check. It does not
cover other operating systems, tools outside those environments, native
builds, optional-tool suites, CodeQL, the secret scan or the merged tree. It says
when the branch lacks commits from `origin/main`.

##### Prepared runners and reconnectable attempts

For an already prepared checkout, `--check-ready` checks the selected Pixi
packages against their locks and runs the existing tool-readiness probes without
executing the plan. It does not provision a runner. Missing inputs return 2.
Prepare each selected Pixi environment with `just certify-setup -e ENV` (for
example, `-e dev` and `-e lint`); `pixi install` alone does not retain the pinned
PyPI wheels required under `out/certify/inputs/wheels`. The `lint` setup also
checks host prerequisites: the offline daemon Go module cache, plus Git Bash
and PowerShell 7 on Windows. Prepare those before `just certify-setup -e lint`.
For app lint, prepare
`gui/.venv` with `uv sync --locked` in `gui/`; readiness checks it with
`uv sync --locked --check --offline` without installing or syncing anything.
These probes are not a guarantee
that every tool will work: the checks still report compilation and runtime errors.

`--attempt NAME` opts into prepared-only execution with a one-shot claim. It does
not install Pixi environments or sync the app's uv environment. Its logs, summary
and atomic `receipt.json` are under `out/preflight/attempts/NAME/`. Names contain
only letters, digits, underscores or hyphens and start with a letter or digit.
The receipt binds the exact head, base tip and merge base, tracked dependency
pins, selected stages, resolved bug numbers, commands and worker option. Both
before and after execution, the checkout must be clean and those inputs unchanged.
Use fixed commit IDs for `--base` and explicit `--bug` flags when recovering
without reading GitHub issue labels.

On Linux hosts with the coordinator's durable launcher, run from the prepared
checkout, under a lease sized for the selected checks. For example (replace
`BASE_SHA` with the full base commit ID):

```sh
agent-coord run --cores 2 --mem 5G --label "preflight readiness" -- \
  pixi run --locked --no-install -e dev python scripts/ci_preflight.py \
  --base BASE_SHA --check-ready
agent-coord run --detach --unit preflight-example --cores 2 --mem 5G \
  --label "preflight attempt" -- \
  pixi run --locked --no-install -e dev python scripts/ci_preflight.py \
  --base BASE_SHA --workers 2 --attempt example
```

Reconnect to that same checkout and use the same base, bug, stage and worker
arguments with `--attempt example --recover`. Recovery only reads the receipt;
it never starts checks, installs tools, retries failures or takes over a claim.
Submitting the same attempt again also only reads its receipt. A completed
receipt returns the original exit code (including failed checks or missing
inputs); it does not mean every stage was selected. Inspect its selection and
`summary.txt`. Missing, partial, running or interrupted receipts return 2.
Attempt and readiness modes also return 2 for dirty or changed inputs and other
errors that prevent a complete result, including mismatched recovery inputs.
Exit 1 is reserved for checks that executed and failed in those modes.

An observer's SSH disconnect does not stop a worker launched by the coordinator's
`--detach` service. Worker loss is different: a killed worker may leave a
`running` receipt permanently. Inspect the coordinator job and its logs before
choosing a new attempt name; do not delete the old claim or automatically retry
it. No PID-based takeover or automatic retry is provided. Do not use ad hoc
background shells for durable execution. Receipts are local diagnostics, never
certification evidence; all existing hosted and exact-head checks still apply.

Replayed on the pre-fix heads of four batches that each needed another ready
round (18-core Linux ARM64, 8-core and 5 GB lease):

| Batch | Hosted minutes on that head | Failures caught | Missed | Preflight time |
|---|---:|---|---|---:|
| #3101 (`2be9fc39e`) | 214 | Retired command name, UP017 count, release-gate run title | A startup race in a VM test | 18.5 min |
| #3103 (`218e76fdc`) | 179 | Import guard, Tools form help for a new option, two DeepVariant tests in the replay | A browser test that failed only sometimes | 16.9 min |
| #3107 (`4f8645591`) | 285 | `resource_policy` fan-out limit | None | 17.5 min |
| #3110 (`b7857d043`) | 173 | Untyped pytest decorators in the `lint` environment | None | 23 s (`static` only) |

The policy results came within about 3 minutes. The `tests` stage took about
8 minutes and found none of these failures.

GitHub's PR commit connection stops at 250 nodes even when `totalCount` is
larger. For that capped response, the metadata check requires a full-history
checkout, walks every commit in the event's base-to-head range, and requires its
count to equal GitHub's reported count. API-visible commit messages must match
Git, and every Git commit receives the same attribution checks. Shallow history,
a count mismatch or inconsistent API data still fails closed (#3176).

#### Certifying a PR

Keep owner PRs in draft while reviewing. Run the scoped local preflight, batch
fixes, and finish the review of the current pushed SHA before requesting
certification. Complete the single automatic Copilot round or record a local
review of that head. Read the diff and map every finding to a fix or a recorded decline.
If no substantive review completed on an earlier head, including when Copilot
never finished, the local review must be substantive. Fix verification covers
only already-reviewed scope; review new scope substantively and keep independent
review by a model different from the author's for risky content. Handle all actionable threads and obtain any required
approvals. Trivial site/docs batches need only the Copilot round. Push one
batch of fixes per review round. Do not re-request Copilot after a fix or
merge push. If findings keep coming after two fix rounds, keep the PR in draft
and escalate to the owner.

Do not certify each round. Attempt each eligible layer once on that head,
reuse only valid evidence for that SHA, and cancel stale work. Refresh only
for conflicts or if main changed the same area, such as generated files or
the help budget.
If a necessary fix or refresh changes the SHA, return to draft and settle review
again before certification or a new ready matrix. Drafts run no validation jobs.

Use the existing ready router, not a separate path allowlist:

| Routed work | Local candidates beyond generic |
|---|---|
| CLI source/tests, shared runtime inputs, assets/native files read by CLI tests, or broad fallback | Non-empty CLI lanes: Ubuntu → Linux x64; macOS → macOS ARM64; Windows → Windows x64; ARM64 → Linux ARM64 (for platform-relevant paths, imputation selections, proven moves or broad fallback; full ARM64 runs nightly). Routed optional integrations add Linux x64 for CLI changes. |
| Prose, docs, site or CI policy/workflows without CLI inputs | None. Keep routed docs, site, policy, OS smoke and optional-tool checks hosted if not covered. The owner prose fast path still applies. |
| GUI/native-only without CLI inputs, or pure moves | Preserve the separate GUI/native gates and hosted move guards. |

Mixed diffs take the union; a policy or site edit cannot mask a CLI input.
Add `CI_POLICY = True` at module level to a test in the CI-policy lane. The
selector discovers those modules under `tests/`, without importing them. New
`tests/test_ci_*.py` modules must declare the marker; a small legacy exception
set in `scripts/ci_repository_paths.py` preserves other lanes. The ready router
checks the declaration in the changed test's PR head Git blob, not by importing
PR code or trusting its working-tree copy. A missing, computed, rebound, or
unreadable declaration does not register a test. Deletions keep their previous
classification using the merge-base blob.
Choose an immediately available slot of the exact native platform with prepared
inputs. Otherwise record hosted fallback, without provisioning or retrying on
that head. A local test failure is actionable, not a host-unavailability
exception. Keep ready admission and the passing current-head hosted `required`
verdict; jobs without matching evidence still run hosted.

On a clean checkout, use `just certify --generic-only` for generic and
`just certify --platform-only` on each selected native host except Apple
silicon. On Apple silicon, plain `just certify` runs the generic checks only.
For the native lane use `just certify --remote macos-arm64 --platform-only`
from the controller.
On shared hosts, check local PR prerequisites **before** requesting a lease.
For the generic layer:

```sh
just certify --preflight --generic-only &&
  agent-coord run --cores 4 --mem 8G --label "wgse certify generic" -- just certify --generic-only
```

For a local native layer, use `--platform-only` in both commands and size the
lease for that platform and selection. The preflight checks the clean checkout,
pushed open PR head, writer access and presence of the selected Pixi
environments. It does not run `git fetch`, install dependencies, hash retained
inputs, run tests or post statuses. If it names a missing base commit, fetch
that commit and run the check again. The actual run checks the PR head again
and still verifies the locked packages, retained wheels and any required
reference inputs.
Remote and release-tag certification use their own preparation checks.

The host platform is detected, never overridden; Linux x64 cannot certify ARM64,
macOS or Windows. All selected tests run locally in full, without CI's
passed-test cache. Local and remote certification ignore inherited pytest
options and plugin settings. Use `--workers` or
`PYTEST_XDIST_AUTO_NUM_WORKERS` to control parallelism without changing test
selection. Lint, strict typing, changed-file lint, routed docs/site checks
and the selector's complete affected CI-policy union form the generic layer.
Windows requires the Python executable's PE machine to match the OS's native
machine. Native ARM64 qualification runs do not issue Windows x64 attestations.
Logs/JUnit live in `out/certify/<sha>/<layer>/`; successful exact-head statuses
include machine, test count, duration and the full log SHA-256.

Certification selects tests from the head it certifies, even when a trusted
certifier runs its own scripts from a main checkout: the changed paths are the
head's diff against its merge base with the PR base, and the import graph and
test files are the head's own. A test that main added after the PR branched
isn't in the head, so it isn't selected. Hosted PR CI runs its routed selection
on the merge ref, which includes such tests where they are routed. The merge
queue only collects the full suite on the merged tree and executes the bounded
smoke set, so a main-only test outside both can first run in the nightly full
suite. Every test the PR adds or edits is in the head and stays
selected; nothing is dropped after selection, and `ci_run_tests.py` still
refuses a selection that names a missing file (#2417: certification selection
named a test only main had).

Certification never provisions its execution environments, including inside the
nested pytest runner (the installer regression still exercises its own isolated
installation sandbox, exactly as CI does). Prepared default/dev environments are mandatory,
with vep-rs for Ubuntu/macOS, gatk/vep-rs for Windows, vep for Linux ARM64, and
the routed supplemental tools. Installed conda URLs/builds/checksums and Python
versions/RECORD integrity must match `pixi list --locked`. Retain each pinned
PyPI wheel as `out/certify/inputs/wheels/<sha256>.whl`: validation checks its
lock SHA-256 and compares installed files with the wheel, without downloading or
installing it. Missing archives refuse certification. Editable Python packages
must point to this checkout. Dependency updates require explicitly refreshed
environments and `just certify-setup` artifacts matching the new lock; stale versions or
changed wheel URLs/hashes cannot reuse old provenance. Both layers enforce this.
Ubuntu/macOS full suites also require the retained bootstrap archive at
`out/certify/inputs/wgsextract-reference-bootstrap.tar.gz` with its
pinned SHA-256, byte-matching installed bootstrap support files, the pinned hg19-to-hg38
chain and pinned hs38 genome. Retain the bootstrap archive separately when preparing
certification inputs: the normal bootstrap command removes it after extraction.
Missing or unprovable reference inputs refuse certification with the missing
path and setup command; no downloads occur during certification.

The router executes only the verifier from the PR's **base SHA**, before checking
out PR code, with isolated Python. A missing base verifier or any change to the
verifier file falls back to hosted checks. Therefore the bootstrap PR adding the
verifier cannot itself skip hosted tests; its first trusted skip can happen only
after landing. Forks are excluded before the verifier executes. The verifier
accepts only the latest successful status on the exact same-repository head,
created by an account with write, maintain or admin permission. Missing
permissions and API errors fail closed. Writers can already push to main:
this is an attestation at the same trust boundary, not proof against a malicious
writer. CI needs `statuses: read` and the collaborator-permission API's
**Metadata: read** (implicit in `GITHUB_TOKEN`); local `gh` needs commit-status
write and PR-comment write access. No privileged token is given to PR code.

Regular pytest selections run in their routed OS lanes. The generic
certification is separate: it covers lint, types and applicable policy checks,
not a partition of the regular suite.
When `local-ci/generic` and every routed platform status pass on the exact
head, the PR area workflow skips its hosted test suites. Ubuntu tests require
both `local-ci/linux-x64` and `local-ci/generic`; each other OS can still use
its own attestation when certification is partial. Missing, failed or pending
attestations fall back to hosted checks for the missing layers. Linux x64
is also required when optional-tool tests are routed. Non-test gates still run
as configured: routing, lint, type checks, site/contract checks, gitleaks and
CodeQL. Separate GUI and security workflows are not replaced by CLI statuses.
The `required` and ready-gate verdicts still require successful routing and
hosted gates. Merge groups never consume attestations.
Setup refusals, missing inputs and interruptions clear pending attestations with
`error` (“Not certified … hosted CI covers this SHA”), not `failure`. Only a
test runner report containing failed tests produces `failure`. Landing still
requires the passing hosted ready run; non-success local attestations never
make that otherwise-passing run fail the landing gate.

#### Remote certification on owned hosts

Register SSH aliases and their native platforms in a controller-side
`config.toml` (keep the file outside the Git checkout, or ignore it locally):

```toml
[[certification.hosts]]
alias = "windows-host"
platform = "windows-x64"

[[certification.hosts]]
alias = "windows-backup"
platform = "windows-x64"

[[certification.hosts]]
alias = "mac-host"
platform = "macos-arm64"
checkout = "scratch/wgse-cert"
```

Push the branch, then run from its clean **branch checkout** on the controller,
at the pushed PR head (not a detached checkout). The certifier finds the PR
from the current branch. Keep that checkout and its tools in place until the
controller finishes publication and cleanup:

```sh
just certify --remote windows-x64 --remote-config /path/to/config.toml --platform-only
just certify --remote macos-arm64 --remote-config /path/to/config.toml --platform-only
```

`--remote` accepts a registered alias or a platform. For a platform it tries
hosts in listed order and skips hosts that fail the SSH, checkout, disk or
native-platform probe, or whose controller lock is busy. It does not retry a
failed or interrupted test on another host. Only hosts listed in the
remote-hosts configuration file are eligible; there is no built-in fallback.
If `--remote-config` is omitted, the controller reads `config.toml` in its
working directory. `checkout` is a directory relative to the SSH user's home;
it defaults to `src/wgsextract-cli`. Use `scratch/wgse-cert` for an isolated
Mac checkout under `~/scratch`. Absolute paths, traversal, spaces and shell
syntax are rejected. Probe, bootstrap, heartbeat supervisor and cancellation
all use the same configured checkout, including its retained inputs and logs.
The probe rejects symlinked checkout directories (including parent directories
below the resolved home).

##### Precertify macOS before batch ready admission

Local macOS certification is the standard step before marking a batch PR
ready. Certify every routed Mac job: the CLI native platform lane, GUI tests
(`gui-ci`), Tauri checks (`gui-rust`), GUI and CLI setup, and the four native
build workflows below. GUI test (`macos-26`) is the `gui-ci` test job, not an
additional certification layer. Keep hosted fallback for any head whose
setup, workflow or evidence cannot be certified; do not bypass trust checks
to make its forecast zero.

Use the exact pushed head and current PR base, with the controller loaded
from a clean checkout of that base. A private fleet wrapper may select
registered Macs and run these commands, but it must recheck both SHAs and
verify that no routed macOS demand remains before reporting success. An
unreachable or battery-powered laptop need not block work on an available
AC-powered Mac. Keep resource leases and the remote supervisor's termination
acknowledgement; do not replay a disconnected job whose stop is unconfirmed.

From the reviewed, pushed PR branch, name the workflows whose Apple silicon
jobs need replacement. Use their filenames without `.yml`:

```sh
just certify --remote macos-arm64 --workers 2 --builds glimpse2 mimalloc gui-rust
```

`--builds` alone runs only those jobs. Other choices are `fastvep`, `vep_rs`,
`gui-ci`, `gui-dev-setup` and `dev_setup`. If PR area checks also select
`macos / test-macos / all` or a smaller native selection, prepare that head's
native inputs first and add `--platform-only`. For example:

```sh
just certify --remote macos-arm64 --workers 2 --platform-only --builds gui-rust gui-ci gui-dev-setup
```

Keep writer credentials on the controller only. To run the controller from
a clean checkout of the trusted PR base while the current directory is the
pushed branch checkout, replace `just certify` above with
`python -I "$TRUSTED_BASE/scripts/ci_certify.py"`. Keep the host registry
outside the branch checkout and pass `--remote-config` with its path.

The controller holds one host lock, posts a separate status for each build,
then runs the selected native tests with `--prepared-only`. If a build is
refused, only its own hosted job stays: the controller goes on to the next
build and the native tests, then exits with an error naming the builds it
didn't certify. It stops at once if the PR's head or base moved. The native
`local-ci/macos-arm64` status links to the exact base and head comparison
that selected those tests. A changed base, a missing link or a report with
no executed tests leaves the native lane hosted. A build status cannot
replace the native tests. Pure-move guards still run hosted.

Use a registered alias instead of the platform to select one Mac. Set its
`mem` lease to fit the machine and the largest selected job.
The worker needs `agent-coord`, Pixi, Python 3.11+ and Xcode command line
tools. Supply rustup and its `cargo` and `rustc` proxies together in
`$CARGO_HOME/bin` (default `~/.cargo/bin`) or one directory on the worker's
SSH `PATH`. Homebrew's `rustup` also works, even when `cargo` on the `PATH`
comes from its separate `rust` formula. Put Node 24 and npm together in a directory on
that `PATH`; the runner looks past newer Node versions in Pixi. Supply Go
matching `daemon/go.mod` and gofmt. GUI setup exposes only those two tools
from their installation to the fresh shell, even when Go shares a directory
with Node or Cargo. The locked dev environment provides Python 3.13.
Setup jobs can download tools into a disposable home.

Certify before marking ready. If a hosted run has already queued, an
attestation cannot change its matrix. Cancel the stalled run and **rerun the
whole affected workflow** on the same SHA (`gh run rerun RUN_ID`), including
the verifier. Rerunning only failed jobs can reuse the old routing decision.
Wait for the replacement run and the ordinary `required` and ready checks.

The worker runs the workflow's shell steps in a fresh checkout holding, like
the hosted one, a single commit and no tags. It substitutes
the macOS matrix values and hashes the files the job would upload. Nothing
is released. The controller posts `local-ci/macos/<workflow>/<job>` on the
exact head. Its description gives the first 24 characters of the SSH alias,
elapsed seconds and full SHA-256 digests in unpadded base64url. `log` covers
the streamed log. `art` covers one artifact, or the sorted `sha256sum`-style
manifest in that log for multiple files; `-` means no artifact. To exercise
a job on a leased Mac without posting anything, run
`pixi run --locked -e dev python -m scripts.ci_macos_pr_build --dry-run glimpse2`.

The Ubuntu verifier runs only base-SHA code. It requires a same-repository
PR, unchanged verifier, latest successful status from a current writer and
matching job evidence. Missing, unreadable, stale or unsuccessful evidence
retains the hosted job. Because local setup substitutes for hosted actions,
the controller and verifier compare Git object IDs at base and head. Changes
to `pixi.toml`, `pixi.lock`, `.github/actions/`, the certification scripts
or any `scripts/` module they import, directly or indirectly, require all
hosted Mac checks. This
includes the selector and reference store. Changes to `verify-macos-build.yml`
require hosted builds.
Changes to an individual workflow, including action pins, require its hosted
job. Changes to the PR area or native test workflows require hosted native
tests. Only the certified macOS row disappears; other
platforms, dispatches, releases and merge groups keep their checks. The
ordinary `local-ci/macos-arm64` test status cannot replace a build.

##### Remote worker safeguards

The controller enforces the same clean, pushed, same-repository open-PR and
writer checks as local certification. It holds a local `agent-coord` lock named
for the selected alias and bound to the controller PID, including for Windows
workers. All controllers sharing a coordinator must use the same alias for a
machine. SSH requires a known host key and noninteractive authentication.
SSH agent, port and environment forwarding are disabled.
Workers need neither `gh` nor a GitHub token; configure the worker checkout
for public HTTPS, without credential-bearing remotes or extra Git hooks.

Prepare an isolated clone at the configured `checkout` on each registered
machine (`~/src/wgsextract-cli` by default) and ensure Git and locked-compatible
Pixi are on the SSH user's PATH. Use a
dedicated **real directory** at that path, not a junction or symlink to another
checkout: editable-package provenance compares resolved paths with the installed
package URI. Pixi environments are not relocatable; after moving a checkout,
reinstall its locked environments and rerun setup rather than editing prefixes.
POSIX workers need `python3`; Windows uses OpenSSH and PowerShell with Python
from `pixi install --locked -e dev` in that clone. No administrator access is
needed for certification. Check the worker's resource coordinator before
preparing inputs. If `agent-coord` is present on the worker, the test invocation
uses its resource lease and a worker-side `wgsextract-certification` lock.
On hosts without it, coordinate explicitly with anyone else using the machine.

The bootstrap fetches the exact pushed head and base SHAs over public HTTPS
and creates `<checkout>/scratch/certify-<head-sha>` as a detached
worktree if absent. It starts the worker with isolated Python and puts the
checkout after the standard library on the import path. Branch names never
enter the remote command. Remote
certification uses the same native platform or generic commands as local
certification. Prepare locked environments and retained inputs separately
from ready admission; if required inputs are absent, fall back to hosted
checks rather than provisioning or retrying for that head. Use
`--prepared-only` for coordinated remote attempts; the test phase uses
`--no-install`.

##### Persistent Windows and macOS guests

A persistent native VM can be a registered SSH host just like a physical
machine; it is **not** an Install Lab clean-install guest. Keep its checkout,
prepared inputs and SSH identity separate from disposable Lab clones. Start
and stop it with `scripts/ci_certify_vm.py`, run on the machine that hosts the
VM. It holds a resource lease and a VM lock until the guest has stopped, waits
for SSH, runs your command, then shuts the guest down from inside.

Add the guest to the private file that lists its `[[certification.hosts]]`
entry. Nothing about a machine belongs in the repository:

```toml
[[certification.vms]]            # a macOS guest in Tart
alias = "mac-host"               # the same alias as its certification host
driver = "tart"
vm = "my-certification-vm"
cores = 4
mem = "24G"                      # host lease; larger than the guest's RAM

[[certification.vms]]            # any other guest, such as Windows under KVM
alias = "windows-host"
driver = "command"
start = ["/path/to/start-guest"]
lock = "windows-vm"              # shared with anyone else who uses this VM
cores = 8
mem = "20G"
```

```sh
python scripts/ci_certify_vm.py check mac-host --remote-config /path/to/config.toml
python scripts/ci_certify_vm.py run mac-host --remote-config /path/to/config.toml --dry-run
python scripts/ci_certify_vm.py run mac-host --remote-config /path/to/config.toml -- \
  just certify --remote mac-host --remote-config /path/to/config.toml \
  --platform-only --prepared-only
```

`check` never starts the guest. It exits 0 when the guest could start now, 75
when the host is busy, and 1 when the setup needs a fix, such as a Tart guest
too small for its certification lease. `run` without a command holds the guest
for setup work until Ctrl-C or SIGTERM. Otherwise `run` returns the command's
exit status, or 3 if the command passed but the guest had to be stopped by
force. The guest's boot output is in `out/certify/vm/<alias>.log`.

The launcher installs and changes nothing on the host. Its owner does this once:

- Install `agent-coord`, OpenSSH and, for Tart guests, Tart. Create the guest.
- Give the SSH alias a key login that needs no prompt, and record the guest's
  host key. Tart can give a guest a new address, so look it up on each
  connection. Keep the `&&`: without an address, `nc` would connect to the Mac
  itself.

  ```text
  Host mac-host
    User admin
    HostKeyAlias mac-host
    ProxyCommand sh -c 'ip=$(tart ip my-certification-vm) && exec nc "$ip" 22'
  ```

- On macOS and Linux guests, let the SSH user shut down without a password. A
  macOS sudoers rule is `admin ALL=(root) NOPASSWD: /sbin/shutdown -h now`; on
  Linux allow `systemctl poweroff`. Windows needs an account that may run
  `shutdown /s`.
- Give a Tart guest room for its certification lease (14 GB by default on macOS),
  its coordinator's reserve and macOS itself. While it is stopped, run for
  example `tart set my-certification-vm --memory 20480`, or set a smaller `mem`
  on its `[[certification.hosts]]` entry.
- For the `command` driver, `start` must run the VM in the foreground until it
  shuts down. Don't use QEMU's `-daemonize`; end a wrapper script with
  `exec qemu-system-x86_64 ...`.

All macOS guests share the
[Install Lab VM lock](install_testing.md#local-vms-on-owned-hosts). The guest is
shut down from inside because `tart stop` can lose recent writes, including
setup receipts and remote cleanup acknowledgements.

Size the host lease above the guest's assigned RAM to cover QEMU/Tart overhead
(for example, a 16 GiB Windows guest may need a 20 GiB host lease). If the guest
runs its own coordinator, leave enough guest memory for the certification lease
**plus that coordinator's reserve and the guest OS**; an 8 GiB guest cannot
admit an 8 GiB test lease with a reserve. Check admission before preparing a
head. Without a guest coordinator, the lifetime host lease covers the workload;
coordinate guest access explicitly.

Check free space **inside the guest at the checkout**, not only on the physical
host. On Windows inspect the checkout's volume; on macOS use `df -h` at the
checkout and `diskutil list` / `diskutil apfs list`. A larger Tart virtual disk
does not imply a larger APFS container: a clone can retain its original small
filesystem with unused space after a recovery partition. If expansion is
needed, follow [Tart's disk-resizing procedure](https://tart.run/faq/) under the
shared VM lock, confirm current disk identifiers, then boot normally and check
free space again. Do not delete caches or lower the reserve to pass admission.

Before ready admission, prepare **each new pushed head** inside the guest:

1. Fetch the full head SHA over public HTTPS in the dedicated clone. Create
   `scratch/certify-<head-sha>` as a detached worktree, or inspect the existing
   worktree for that SHA; verify exact HEAD and a clean tree.
2. In that worktree, run `pixi install --locked` for default/dev and the native
   selection's required environments. Do not copy environments from the
   primary clone or an older head.
3. Prepare offline build inputs and host prerequisites **before** setup, because
   setup checks them whenever it prepares native environments: run
   `pixi run --no-install -e dev go mod download` in `daemon/` and
   `pixi run --no-install -e dev npm ci --ignore-scripts --no-audit --no-fund`
   in `gui/next/` (`npm.cmd` on Windows). On Windows, verify fresh
   noninteractive SSH sessions find Git Bash's `bash` and `sh` and
   PowerShell 7's `pwsh`. Certification never installs these tools.
4. Run `just certify-setup` with the same repeated `-e` list to retain and
   validate wheels. For macOS product suites, also prepare `--reference` or
   reuse the verified shared library with `--link-reference`, then run
   `pixi run --no-install python scripts/ci_certify_inputs.py --reference` in
   the exact-head worktree. Windows x64 certification does **not** need the
   reference library or `--link-reference`.
5. Revalidate prepared inputs, exact HEAD and clean status before the
   controller's `--platform-only --prepared-only` invocation. Preparation is
   not certification; a prepared primary clone or old head is insufficient.
   Afterward retain logs/results and the real remote cleanup acknowledgement,
   then shut down the guest gracefully. Verify newly prepared state survives
   a shutdown/reboot before relying on it for later runs.

Resource-coordinator leases may give commands a small, quota-limited private
temporary directory. Large pytest trees can exhaust it despite ample checkout
disk space. For preparation and manual test drivers, set per-run `TMPDIR`
(and `TMP`/`TEMP` where used) **inside the lease** to an absolute directory under
`out/`, and put explicit pytest `--basetemp` there too. Keep paths short on
Windows for native tools' path limits. Do not redirect tracked outputs or
change the certifier's own temporary-path handling to bypass its checks.

The worker's filesystem must start with 30 GiB free. A one-second watchdog
stops the worker below 26 GiB to preserve the 25 GiB reserve. Loss of SSH or
30 seconds without a five-second controller heartbeat cancels setup and
tests using a Windows kill-on-close Job Object or the worker's and observed
descendants' POSIX process groups. A fresh SSH connection confirms cleanup
before the controller unlocks the alias, including after a transport failure
or SIGTERM.
If confirmation fails, the controller skips the explicit unlock. The
coordinator releases the lock when the controller exits, even after SIGKILL.
The worker admits only one bootstrap at a time and refuses retries until the
previous run's cleanup is recorded. If the worker supervisor failed before
recording cleanup, confirm the matching run and its descendants have stopped
before removing `active` from `<checkout>/out/certify/remote-control/`.
The worker checks the native platform, clean tree and HEAD before and after
execution. Logs stream to `out/certify/<sha>/remote-<alias>/<layer>/run.log`;
only the controller publishes `local-ci/<platform>` and (if requested)
`local-ci/generic`, with the alias and full log SHA-256. Missing or mismatched
results produce no successful status. Tests that actually fail produce
`failure`; refusals and interruptions during a run produce `error`.

Windows x64, macOS ARM64 and Linux ARM64 statuses can replace their routed
suite or workflow-only smoke, not a different platform or the package and
real-data benchmark smoke. Edits to remote certification route its supervisor
regressions to native OS smoke jobs even without a product-code change.
Linux x64 certification requires the locked environments for affected optional
integrations, in addition to the normal platform inputs. The fresh Windows
imputation install stays hosted when affected, even with a passing certificate;
certification validates tests against the environment already on its host.
Pure moves still run hosted merged-tree import and collection guards.
Changes to CLI package Python sources also run the compact help budget test on
the merged tree. Separate ready PRs can each pass the budget but exceed it
together; the queue runs just that test, not the full help suite.
Sparse selected PRs save less.

### Decisive test selection rollout

[#1339 (decisive test selection)](https://github.com/WGSExtract/wgsextract-cli/issues/1339)
changes the selection policy in stages.

1. Collect a versioned dependency map on trusted Linux x64 main/nightly runs.
   Record the source SHA, run and attempt, platform, interpreter, lockfile,
   and test/tool profile. Report missing or incomplete evidence explicitly.
2. During rollout, report what the decisive selector would choose next to what
   the current selector chooses. Record the diff/base/head and tested tree,
   map provenance, selected and omitted test files, rule reasons, and
   unmatched inputs. The report does not control test or job selection,
   cache reuse, certification, or the `required` result.
3. Enable symbol selection only for regular Linux x64 pytest after stage 2
   lands and the gate passes draft review, local checks and certification.
   The [owner approved enabling it without a 20-PR wait](https://github.com/WGSExtract/wgsextract-cli/issues/1339#issuecomment-7088656005).
   The gate verifies its map on its own PR and retains current selection if
   the map is missing, stale, incompatible or the analysis fails. A
   passing shadow report cannot show that a test absent from both selections
   passed. Keep the existing selector for other platforms.
4. After the [CI consolidation audit (#1929)](https://github.com/WGSExtract/wgsextract-cli/issues/1929#issuecomment-7366471068),
   stop hosted shadow comparisons. Record the decision that actually ran and
   the pytest evidence from that tree. Keep the legacy/fast fallback and
   nightly replay; advisory results cannot justify narrowing the enforced set.

The decisive rules cover the complete diff, including both sides of moves
and the base tree for deletions:

| Changed input | Select |
|---|---|
| Observed Python function body | Tests that executed the function |
| Module/class initialization, imports, signatures or defaults | Observed module users and literal importers |
| New or unobserved function | Tests of known callers within two static hops, plus explicit symbol and module consumers |
| New Python module | Tests of the head's importers and callers with local imports |
| Shared helpers and fixtures | Helper callers and fixture users; autouse fixtures select their directory scope |
| Data or generated files | Observed and static readers |
| Package/tool manifests or locks | Users of the changed packages or tools in the affected environments |
| Native, packaging, shell or CI inputs | Declared tool/package families, static readers and existing routes |

Always include changed or added tests and applicable contract tests. A
universal dependency such as root pytest configuration, the interpreter or
a root autouse fixture can select the entire lane; name the scope in the
report. An unmatched input is a gap to investigate. Before relying on the
new selector, give it a declared consumer or contract test, or record a
reviewed reason why it has no runtime effect. Unknown inputs do not
implicitly select every test under the decisive policy.

The daily backstop runs the full regular Ubuntu suite on latest `main`
without reusing a prior push's pass. It refreshes the existing test-result
cache ([#915 (passed-test cache)](https://github.com/WGSExtract/wgsextract-cli/issues/915)).
Main pushes can avoid repeating that exact SHA's queue passes, but not the
files the queue skipped. Keep test-selection receipts for the tested trees.
If the backstop fails, rerun only the failing tests on
first-parent main trees since the last comparable full pass to locate the
first reproducibly bad commit. Do not infer a miss from timing or from a
single failure: distinguish omissions from flakes, runner failures and
interactions between merges. File a `ci-automation` issue for a confirmed
omission, naming the PR, failing test and selection rule, and requesting a
selector regression. This does not replace other OS, smoke, installer,
certification, or merged-tree guard coverage.

The replay estimated 39.2% fewer regular Ubuntu pytest minutes and retained
all 140 independently identified test targets and the known escape tests
and guards. The historical replay is a cost estimate, not evidence from
live shadow runs.

### Current per-test PR selection

`scripts/ci_select_tests.py` selects individual test files, not whole areas.
Its AST import graph follows transitive imports, relative imports,
`from package import submodule`, and package initializers. Literal
`command_handler` targets and the finite `CommandRegistration` registry from
#804 (lazy CLI startup) are resolved without importing application code.
The selector scans Python source in string and byte literals, including
`python -c` commands. It follows static imports, literal dynamic imports
and `runpy.run_module` targets, including multiline imports in templates.
It can combine literal fragments joined with `+` or `join`. It does not
execute code to discover generated scripts.
When it detects an import with an unresolved target, including a module
name built with string formatting or a placeholder it cannot parse, it
includes the tests that reach the import. The same applies to computed
`sys.executable -m` targets after interpreter options, including in joined
argument lists and direct `asyncio.create_subprocess_exec` calls.
If a CLI entry-point test reaches one, selection fails open to `all`.
Literal module names used by subprocesses and patch targets also participate.
Applicable conftest modules are implicit imports of every test. Shared helper
imports therefore participate transitively too, including sibling test
modules used as helpers; their literal file inputs propagate to importers.

Tests are selected when they reach a changed Python module, directly change,
or read a changed path/glob recorded by `test_inputs`. Declare source-tree
scanners in `STRUCTURAL_TEST_INPUTS` so an unimported Python file still
selects its import-layer and text-newline checks. Both the current and
decisive selectors use these declarations.

Changes to conftest, shared fixture data (`tests/fixtures/`, `tests/data/`),
the dependency manifests/lockfile, deleted modules and unknown paths trigger
broad fallback. Shared test modules such as `tests/server_helpers.py` or
`tests/disk_volumes.py` select their transitive importers and any literal
readers, including tests that import them by bare name through pytest's
`tests/` path. HTTP limits and job-log tests live in
`tests/test_server_http_limits.py`; reference-library and dependency queries
live in `tests/test_server_queries.py`. Other paths with declared readers
(#2292) select only those readers:

- **Packaged JSON Schemas** (`src/wgsextract_cli/assets/schemas/*.json`): the
  schema generator and output-contract scripts, tests that call a
  `load_schema()` helper (only tests call it), and tests that name a schema
  file.
- **Python under `gui/`**: root tests that read any Python file or wildcard
  path in the same top-level `gui/` directory, because those scripts import
  their neighbours. GUI CI runs the app's own Python tests.
- **Root tool configuration** (`.pre-commit-config.yaml`,
  `.git-blame-ignore-revs`, `justfile`): the tests that read them. The
  developer setup workflow (`dev_setup.yml`) covers `justfile` and pre-commit.
- **Go daemon**: server tests read `daemon/`. The Windows ARM64 stand-in
  launcher also depends on its own Go package, `internal/winjob`, `go.mod`
  and `go.sum`. Keep `EXPLICIT_TEST_INPUTS` in `scripts/ci_test_dependencies.py`
  in sync when the launcher starts using another Go package.

A test or module that runs the CLI depends on the command groups it names, not
on every command, when the selector can read the group (#2606). Write the group
as a literal first argument, as in `run_wgsextract("reads", *args)`; a group
held in a variable selects the tests for all commands. Production code that
starts one group in a child process calls
`run_child_command("annotate", args)` in `core/child_command.py`. That helper
builds and runs the command itself, so later changes to `args` can't start
another group. The selector checks its exact source and falls back to all
commands if it changes; update `_is_verified_child_command` with it.

On ready PRs a broad fallback means the fast tier
plus known affected tests; diagnostic and local certification selection can
still request the full suite. Eager package
initializers can legitimately connect many tests: this selector does not
pretend a lazy runtime dispatch is narrower than the static graph.
The current shared fixture helper imports the typed API, whose eager package
initializer connects almost all application modules. Those changes can
select the whole suite even without the explicit `all` fallback. Narrowing
that shared dependency requires a separate fixture/API refactor, not dropping
edges from this safety graph. Other non-Python application resources fail open
because the test-input scanner does not inspect runtime resource consumers.
Explicitly declared generated documentation inputs retain their freshness lane.

The `changes` job publishes `tests` and per-OS selections as JSON test-file
arrays or `all`. The four OS wrappers forward these inputs to the shared
`os_tests.yml` workflow, which passes them through
`scripts/ci_run_tests.py` to `pixi run test-ci`; the duration plan and the
Ubuntu-only partition apply **within** that set. Empty selections
skip jobs, and empty partitions exit successfully. Selections are
validated and passed as argv, never evaluated as shell text. Explicit paths
are filtered using the `test-ci` task's ignore rules so generated-genome and
real-data suites remain exclusively in their dedicated steps.

Non-Markdown `.github/**` and `scripts/ci_*.py` changes select actionlint and the CI
policy/routing/readiness regressions, not the CLI matrix or Install Lab.
The Ubuntu lint job also runs locked, offline zizmor, with reasoned audit-specific inline ignores and shared exceptions in `.github/zizmor.yml`.
`ci_tests` includes their actual transitive script/action readers as well as
the baseline policy checks; the CI job executes that complete selection on
four pytest workers and reports the slowest tests.
Changing an OS matrix workflow additionally exercises **only that OS** in
one lightweight smoke job; changing shared `os_tests.yml` exercises all four
OS smoke jobs. Mixed product/CI changes union their coverage. Declared docs
freshness modules join a product selection before the docs lane is suppressed.
Extra generated-genome, imputation, ONT and Windows vep-rs checks run only
when their test files are affected. The queue instead runs import and test
collection plus a bounded smoke cross-section on affected CLI areas. Nightly,
manual and release candidate runs retain full-suite coverage.

The selector gives tests the transitive dependencies of their `conftest.py`
files. Keep shared home/config isolation in `tests/home_isolation.py` without
application or CLI subprocess imports. Tests that launch the CLI still reach its
entry point through the literal subprocess target in `tests/smoke_utils.py`.
The selector builds its own policy names from the app package prefix: they name
modules the selector recognizes, not modules the selector executes. Real
dependencies shared by fixtures still count: core configuration can still
reach the CLI through the public API.

Local callers can use
`pixi run python scripts/ci_changes.py --base origin/main --head HEAD --print-tests`.
Stdout is only the JSON file array or `all`; no GitHub credentials or output
file is required. `select_tests(paths, repository=...)` remains importable.

Replay with `pixi run python scripts/ci_select_replay.py --limit 50 --output
out/914`. It records each merged PR's files, selected fraction, failed
head-run test names from Actions logs, unavailable logs and misses.
Runner-minute savings are a linear estimate against the documented
125-minute baseline, **not measured billing savings**; environment setup and
fixed jobs do not scale linearly. The replay uses the current graph and
latest PR head, not historical imports or every earlier push. Main/nightly
misses must become selector regressions rather than suppressed failures.

The lightweight documentation job installs the package and documentation test dependencies
**only when its selected Python tests are nonempty**. Prose alone selects only
the repository guards below.
`DOCS_TARGET_INPUTS` in `scripts/ci_test_dependencies.py`, complemented by exact
test-input reads, selects each target independently:

- `tests/test_site_references.py` (generated command, API and configuration
  reference pages and CLI cards);
- `tests/test_cli_help.py` and `tests/test_help_index.py` (help topics/examples
  and the compact discovery cache);
- `tests/test_bump_version.py` (CLI/app site sources, version/distribution docs);
- `tests/test_regen.py` (real Git conflicts and regeneration/freshness checks,
  without bioinformatics tools);
- `tests/test_build_mockup_previews.py` (static branch preview publishing);
- routing/action-policy tests on CI scripts/workflows and test changes, not
  arbitrary prose mentioned by routing fixtures;
- `scripts/validate_site_sources.py` (existing source/front-matter validation).

`DOCS_TEST_TARGETS` in `scripts/ci_test_dependencies.py` is the available target
inventory, not an unconditional test batch. The router outputs `docs_tests`
and `site_validation`. Prose outside `site_src/` selects
only the repository guards; ordinary site prose also runs the source
validator with system Python and no package installation. Reference page
templates and the configuration guide also select the site generation test.
Version/changelog prose does not run release-script tests.

When the CLI lane is selected, `docs_tests` is empty: affected freshness checks
are collected through their imports and declared inputs in that selection.
Freshness therefore runs in one lane, not both. CI-only policy checks likewise
run in their dedicated job, not again in the documentation job.
The same routing/output contract applies to PR and merge-queue diffs, and
`required` still waits for the selected docs or CLI checks. For example,
`site_src/cli.md` cannot bypass the generated-card freshness assertion, and
`native/bench/power.py` runs its unit tests through CLI pytest.

#### Repository guards

Declare `REPOSITORY_GUARD = True` at module level in a test that checks
repository contents across diffs. The retired-command scan in
`tests/test_command_renames.py` walks the whole repository, Markdown included.
No import or path literal linked it to #2386 (a `gui/next/tests/*.ts`-only change
listing retired op names), so that change skipped the scan and merged red main
(#2425). The GUI locator guard below checks test locators against English UI
text. Every non-empty diff selects these guards. They add no CLI lane, and a
path read only by a guard doesn't start one. Alone they run in the documentation
job (and in generic certification). A diff that touches CI paths runs them in
the `ci-policy` job instead, because
`ci_test_targets` selects them and `docs_tests` drops anything in `ci_tests`.
With product changes the CLI lanes collect them, including pure-move PRs
(`scripts/ci_moves.py` / `scripts/ci_changes.py`) and the Ubuntu symbol-mode
impact gate (`scripts/ci_impact_gate.py`, which inherits `docs_test_targets`
into its shared set). Smoke-only OS lanes (`os_selection` when `cli=false`)
omit them because `docs_tests` or `ci_tests` runs them instead. In the
merge queue the documentation or `ci-policy` job runs them for non-CLI entries,
and the queue smoke suite runs them whenever it has runners, so CLI entries
scan the merged tree too. The selector cannot import a guard's skip rules, so
binary or ignored paths select it too.

Cost, replaying today's router over the last 200 first-parent `main` commits: 56
commits that previously ran no test job, almost all GUI-only or Markdown-only,
now run one documentation job per ready push and again per merge-queue group.
No docs-job duration has been measured yet; the estimate is 1–2 billed
runner-minutes each (`ci-policy` setup plus a ~20 s scan). Running the guards
only in CLI lanes would instead have started the four-OS CLI matrix for 76 of
the 200. The replay reads today's guard allowlist, which names #2386's file, so
the old router would replay #2386 into the CLI matrix; when it merged it ran no
test job at all.

`tests/test_ci_changes.py` statically finds root tests that call `os.walk`,
`rglob`, a recursive glob or `git ls-files` on the repository root (directly or
through a helper parameter) and fails until they are declared here.

##### GUI test locator guard

`python scripts/check_test_locators.py` (stdlib on Python 3.11+) checks
JavaScript and TypeScript tests under `gui/next/tests` and `gui/app/tests`.
It checks string literals in `getByRole` names and `getByText`, `getByLabel`, and
`getByPlaceholder` arguments against the built-in and WGS Extract Classic English
catalogues and hard-coded render-source text. It normalizes whitespace, checks
`exact: true` case-sensitively, and otherwise looks for a case-insensitive
substring. The same rules apply to rendered `%{name}` and `{{name}}` templates,
with bounded placeholder values and a static word from the template required
when matching through a placeholder. It does not evaluate the JavaScript or
check regex and computed arguments.
For intentional non-English locators, fixture values, or assertions that obsolete
copy stays absent, put `// locator-guard: dynamic — reason` on the locator line or
the line containing its string. The comment applies only to the last literal
locator on that line. Prefer reusing a fixture value if it already has a variable.

`tests/test_check_test_locators.py` uses the repository-guard routing above and
checks the merged tree in `required` without launching a browser. Its regression
covers #2451: #2420 added a locator for “Run again offline” while #2428
independently renamed the button to “Run again”. This detects text drift, not
whether a string is rendered in a given component or reachable in a given state.

### Test result cache

On top of the selection, `scripts/ci_test_cache.py` (#915, Bazel-style test
result cache) skips a PR's test files whose **exact dependency hash** already
passed. A test file's hash covers:

- every tracked non-Python file, hashed once for all tests. This includes
  Markdown such as `docs/installation.md` and files read through paths a
  test builds at runtime, even when the selector cannot identify the reader;
- every tracked Python file whose change would make `select_tests` pick it (its
  import closure, conftest dependencies and declared file inputs, evaluated
  one file at a time with the selector itself);
- every file whose change makes the selector fall back to `all` (`pixi.lock`,
  `pixi.toml`, `pyproject.toml`, runtime resources, shared fixture data,
  unknown paths);
- how tests run: `os_tests.yml`, the four OS callers, `setup-pixi`, the
  runner, tier and cache scripts;
- the test file's identity, the job (OS, tier, shard), Python version, platform
  and runner image (`ImageOS`, `ImageVersion`). Coverage flags are excluded.

Equal hashes therefore mean the two trees differ only in files the selector
would not run that test for, so a cache skip is never less safe than #914's
selection (a regression test checks this for edits, additions and deletions).
Hashes only see files that exist; each recorded pass also keeps the names of
its tree's files whose deletion selects `all`, and a pass is reused only if
none of them has since been deleted.

Each `os_tests.yml` matrix job keeps one manifest of passed hashes:

| Event | Reads | Records after a passing run |
|---|---|---|
| Nightly or manual full dispatch on main | nothing (runs the full suite) | `test-pass-v1-<os>-<label>-main-<run>` |
| Ready PR push or `ready_for_review` | latest `-main-` and this PR's latest `-pr-` manifest | `test-pass-v1-<os>-<label>-pr-<run>` |
| Other refs | nothing (runs uncached) | nothing |

A lookup is exact set membership, so a stale, corrupt, evicted or missing
manifest can only re-run tests, never skip one whose inputs changed. A run
records only when pytest exits successfully (or finds nothing to collect in a
sparse partition); failed or cancelled runs record nothing. A cache entry is
saved only when it learned new hashes. Manifests keep 14 days, 4,000 hashes
and eight trees' names (tens of KB each), so they cannot crowd out Pixi caches.

**Security.** GitHub scopes caches by ref: a PR run writes only to
`refs/pull/<n>/merge`, readable by later runs of that PR alone, and can read the
base branch's (main's) caches. Only `schedule` and `workflow_dispatch`
runs can write main's scope. A PR therefore cannot poison what main or other
PRs read; at most it can skip its own tests, which its own workflow edits could
do anyway. The merge-queue smoke does not read or write these caches.
Nightly reruns the full suite, including tests not selected before merge,
at the latest main SHA.

Each test job's summary lists the cache-skipped files, where they passed
(`main` or `pr`) and their hashes. Each job's
`tests-<os>-<label>` artifact also holds `test-scope.json`: the files selected
for that job and, for each cache skip, where it passed. To estimate savings, run
`pixi run python scripts/ci_cache_replay.py --limit 60 --junit <main pytest.xml...>`;
it replays consecutive ready runs of merged PRs.

Maintainer scripts share checked Git reads through `scripts/maintainer_git.py` and
streaming file digests through `scripts/maintainer_files.py`. Keep decoding,
trimming, and Git error handling at the caller when they affect output.
The pinned panel and exon source caches also share their downloader: it
checks the digest on every read, and only fetches a missing file when the
caller permits it. Downloaders that replace a bad cache or verify before
publishing a file keep those policies separate.

Keep the certification verifier independent of these helpers. The cache and
selector replay scripts remain available to reproduce historical CI estimates.
The panel expected-count builder and help-index timer are manual tools, not
workflow entry points; retain them for regenerating the pinned panel data and
rechecking cold and warm help timings.

There is no existing general Markdown link/anchor checker. Pages source checks
also run both site builders and the app's site-source validator, without
deployment permissions. The secret scan remains on **all ready PRs and queue groups**,
including docs: routing must not hide a secret in prose.

### Main pushes, nightly and release gates

A push to `main` starts gitleaks and the auto-merge conflict watch. CodeQL
retains its Markdown exclusion; Release, Pages and Copilot setup retain
their path filters. Daemon, Pixi lock/manifest and setup-action changes also start the CLI cache
warmer. Its matrix lists Windows, macOS, then Ubuntu; each job reads current main and builds
and caches the daemon before installing the Pixi environments on that
OS, with only one runner active at a time. Replaced pending runs therefore
cover both cache families rather than dropping one. Admission reserves its
pending macOS slot.
No OS suite reruns on push. The full, uncached latest-main
OS suites run nightly. The release workflow also dispatches the four full OS
suites for the exact tag and blocks publication on failure.

Install Lab, Linux/macOS aligners and DeepVariant, macOS Clair3, GUI Tauri
installer, GUI distribution, PharmCAT end-to-end, Windows GKL/GATK, and CLI
package/benchmark smoke run on dispatch only. The release workflow dispatches
them for the exact candidate and blocks publication on failure. There is no
weekly or nightly run of those separate release-only suites. GUI CI and GUI developer setup still
run on matching PRs and their existing schedule, not on pushes. See
[Releasing](releasing.md) for the release checklist.

Changes to `gui/resources/BuiltinStrings/strings.*.toml` do not trigger
`gui-dev-setup.yml` by themselves. GUI CI still runs the locale linters and the
Classic and New UI tests that load the catalogues. The setup matrix still runs
when a PR also changes a bootstrap or build input, such as the catalogue loader
or a dependency lockfile, and on its existing schedule and manual dispatch.

`gui-rust.yml` runs the Tauri Rust checks on the existing Rust PR paths or by
manual dispatch. It also contains the callable installer matrix for GUI
distribution and Install Lab. Direct runs never build installers, and calls
never run the Rust check matrix. Keeping `gui-ci.yml` separate preserves its
broader PR paths, nightly schedule, lost-runner reporting, and independent
PR cancellation group. No GUI job is part of the `required` area verdict.

Read-set fixture-only PRs (`tests/fixtures/read_set/**`) run the Go library
suite and the two Next unit suites that consume those fixtures (#3271). They
add two Ubuntu jobs: routing (five-minute timeout) and consumers (ten-minute
timeout), with no browser, Windows or macOS jobs. Mixed diffs use the full GUI
route, even when the fixtures are the only paths that match a GUI trigger.
For example, fixtures plus Python implementation/tests or a release note outside
the subtree previously started no GUI workflow; they now add routing, Linux
checks, Windows tests and macOS tests unless certified. Browser routing still
applies: ordinary CLI Python source/tests and release notes add no New UI
browser shards; changes to browser inputs still select those shards. Empty or
uncertain diffs cannot select the fixture-only route. Local preflight retains its existing schema, all-package Go compilation,
app lint and unit checks; fixture-only changes add Go library execution, while
the existing app unit step runs both Next consumers without repeating them.
The macOS admission forecast uses the same route and retains its
conservative fallback for incomplete API diffs. These checks remain separate
from the area `required` verdict and merge-group guards; the readiness checker
blocks a failing or pending GUI consumer job like other standalone checks.

The existing routed Linux New UI browser shards replay the four Classic-derived
plans against the offline mock. Scheduled and manual runs retain the aggregate
report, per-plan reports and step logs as `new-ui-offline-scenarios-shard-*`.
This uses the existing browser run; it adds no runner or PR run. These artifacts
do not qualify the real desktop server or the CLI.

Intel macOS (`macos-15-intel`) builds run only for releases. GUI distribution
includes the Intel installer when given a release `tag`, both for Release
preflight and for repairing a published release. Untagged installer builds
omit it. The fastVEP and vep-rs Conda builds include `osx-64` only for a manual
run with `release_tag`, the same condition that enables publishing.

Markdown-only main pushes therefore start the secret scan and conflict watch,
plus Pages for site sources. See the [docs fast path](../AGENTS.md#docs-fast-path)
for the narrower direct-push permission: policy files and generated references
still require PRs.

All standalone `pull_request` workflows exclude prose-only Markdown diffs
through ordered path exclusions or exact non-Markdown includes (Developer
setup and Linux bwa-mem3 parity). Only `pr_ci.yml` starts: its router retains input-selected documentation
freshness, gitleaks and `required`, including generated-reference checks.
Mixed diffs still select the union of applicable code areas. PR event types
and job-level draft gates are managed separately by #910 (draft PR CI gating).

Adding or removing labels does not start or cancel PR area checks. The landing
validator scopes area checks to the selected ready run. PR runs still cancel
superseded commits; nightly and manual runs are independent of new pushes.

Workflow completions and PR events carrying `ci-red-main` share the observer
queue so they cannot update quarantine state concurrently. Other PR events do
no work and use a separate group per run, so a full observer queue cannot
block their startup. The weekly rollup keeps its own group.

The failure observer treats a cancelled superseded main run as obsolete:
no retry, red-main update or flake exemption from its partial passes.
Cancelled runs do not replace the last conclusive main failure/success used
for PR comparisons, including an earlier failed attempt of a cancelled retry.
A relevant newer main push or nightly success still closes that workflow's
red-main bug. Nightly results refresh the baseline after fixes outside the push
route; unrelated path-filtered pushes do not falsely mark it green.
Manual/nightly retries remain independent and can report confirmed recoveries
even when another run of their event exists.
Main's red/green issue follows the newest conclusive completed push/nightly
result even when a newer push is queued or running. Pending successors only
suppress retries of the older run; they cannot hide a failure or prevent
reporting recovery. A delayed older result never replaces a newer completed
verdict, and closing an old red-main issue does not certify the pending SHA.

### CodeQL language scoping on pull requests (#1373)

A ready PR analyzes only the CodeQL languages whose files it changes
(`scripts/ci_codeql_scope.py`): Python for `.py`/`.pyi`, JavaScript/TypeScript
for the extractor's file types (including JSON, YAML, HTML and XML), and
Actions for `action.yml`. Rust is not scanned (owner decision 2026-11-24: about
52 runner-hours a week with no findings). Changes under `.github/` or to the scope script analyze every
language. Main pushes and the nightly schedule always analyze every language.

GitHub's CodeQL check turns `neutral` ("N configurations not found") and
compares no alerts when a PR lacks a category the base branch has, so new
alerts would pass unseen. An unchanged language therefore does not skip its
matrix leg: it re-uploads the base branch's latest analysis for the same
category and job, then confirms (by SARIF ID and commit) that the PR has
that configuration. If the base analysis cannot be found, downloaded or
uploaded, the leg analyzes afresh; an accepted upload that cannot be confirmed
fails the leg, because GitHub rejects a second upload for the same category in
one run. CodeQL is not part of `required`; the landing validator still rejects
a failing CodeQL app check.

### CLI test time and tiers

Each OS runs all tiers with `-n logical --dist loadgroup`. Hosted jobs explicitly
set `PYTEST_XDIST_AUTO_NUM_WORKERS` to preserve one worker per vCPU: four on
Ubuntu, Windows x64 and Linux ARM64, three on the 7 GB macOS runner. These counts
remain aligned with the shard planner, irrespective of available RAM. The
Ubuntu/Windows merge-queue smoke job and Ubuntu Pixi-refresh job explicitly
retain four workers too. Local
`-n logical` and `-n auto` use the shared memory budget and, outside GitHub
Actions and resource leases, the load from other work, unless an explicit
worker count or the xdist environment override is supplied. A core count that came with
a resource lease is not an override: it is bounded by the leased memory. Without an override,
`auto` starts from physical cores and `logical` from vCPUs; the former used to
select only two workers on four-vCPU Ubuntu/Windows runners (#1305, CI slowdown).
GUI unit jobs similarly pass explicit concurrency: three on Ubuntu/Windows and
two on macOS. A memory warning never changes an explicit count, and each runner
prints its selected count. Older remote certification workers receive their
historical numeric default (four), not the newer `auto` protocol token.
Pixi and reference setup run on each allocated runner; installer validation
and dedicated integration checks run once per OS. The tier definitions remain
available for local diagnosis:

Modules that use shared `out/fake_30x` data must declare
`pytestmark = pytest.mark.shared_fake_data`, including when they use it
through a fixture from `tests/server_data.py`. The planner and scheduler
use that marker to keep all shared-data modules in one shard and on one worker.

On Linux ARM64, the xdist scheduler keeps modules that launch PowerShell
on one worker to avoid overlapping `pwsh` startups (#1831). Other modules
still run in parallel. The lane uses PowerShell from the hosted runner image;
PowerShell crashes still fail tests and are not retried.

- **Core:** every test not explicitly listed in `INTEGRATION_MODULES` in
  `scripts/ci_test_tiers.py`. New tests automatically join this tier.
- **Integration:** the realignment, analyze-workflow, benchmark,
  benchmark-module, pipeline-interoperability, contig-calling, microarray-reuse,
  native-aligner and DeepVariant modules listed there. Whole modules retain
  their shared fixtures and the existing shared-smoke scheduler.
- Affected generated chrM and whole-genome end-to-end tests run on each selected
  OS (after the all-tier suite). Separately configured imputation,
  ONT and Windows vep-rs checks retain their environments when affected.

**Hosted fast tier:** new or unclassified tests stay eligible. In broad ready
fallbacks, the router excludes only the modules explicitly listed in
`NIGHTLY_ONLY_MODULES`. The initial list uses the November 11–25, 2026
inventory: each module had at least 100 reports, over 1.5 aggregate test-hours
and zero failures. Keep security, authorization, integrity and recent-failure
regressions eligible. A known affected test or a direct edit runs even if the
module is listed as nightly-only. Review the list against fresh inventory
before extending it; remove a module if it starts catching regressions.

**Queue smoke tier:** the router selects the areas and rechecks a small fixed
cross-section on the merged tree, including path authorization, HTTP guards,
output contracts and native Windows text behavior. It adds structural checks
whose declared source trees changed, including the import-layer suite's
startup import check, and the [repository guards](#repository-guards) for any
non-empty diff: queued CLI lanes run no selected tests, so for CLI entries only
the queue suite scans the merged tree. It imports the CLI and collects the
regular suite,
then executes the selected tests without a pass cache. During serial collection,
`--warm-repo-scans` starts the existing content-keyed scan warmer in parallel.
It caches content-keyed parsing results, never test verdicts; every guard still executes on the
merged tree. An unfinished warmer is stopped when collection ends, and missing
cache entries are rebuilt normally by the smoke tests. Collection reports whether
the warmer finished, failed or was stopped, and echoes that status to the job
log without changing the collection result. The smoke job has a
10-minute budget; full suites run nightly and before release.

Ubuntu scheduled regular pytest also passes `--real-stand-ins`, exercising caller
stand-in scripts as subprocesses. Caller parity tests compare those scripts with
forced in-process execution in the same suite. Other lanes retain the faster
in-process default. Nightly regular pytest runs are uncached. ARM64 runs its selection in one job.
Ordinary local pytest collects everything. `--ci-tier` narrows collection;
`--ci-shard INDEX/COUNT` is the local stable-hash fallback.

Ready PRs can fan out regular Ubuntu x64, Windows and macOS pytest without
adding a planning runner: the existing `changes` job reads the last usable
full JUnit reports from successful scheduled runs of that OS workflow on this
repository's `main`. The nightly guard can also size eligible full macOS and
Windows nightlies and main-branch dispatches. To measure a full Ubuntu run
without the daily observation instrumentation, dispatch with
`gh workflow run ubuntu_ci.yml --ref main -f balanced-full-suite=true`.
Merge groups, ordinary main
pushes, ARM64 and the daily Ubuntu observation backstop remain single jobs:
they retain exact-SHA replay/cache contracts or produce a single coverage
context map. Missing or partial timing evidence never drops tests; it falls
back to one job.

The planner sums historical case times by module, assigns the longest groups
first to the least loaded job, and uses a stable hash for unknown groups.
Modules, the shared synthetic-data group and modules declaring xdist groups
stay whole. The target estimated
pytest times are 12 minutes (Ubuntu), 15 (Windows) and 22 (macOS); at most
three jobs on Ubuntu/Windows and two on macOS, where only five hosted slots
are available. It estimates each runner's pytest time by assigning whole
fixture groups to workers, not by dividing a single long test across cores.
It uses fewer jobs if the largest bin would exceed 1.2 times the mean, the
split would not reduce wall time, or aggregate job time including repeated
setup would rise by more than 5%. Small selections stay in one job. Shard summaries report estimated
pytest time before cache skips and actual elapsed time for the test step.
For a sharded Ubuntu PR, a single symbol-selector decision precedes the
split, and one selection receipt combines the shards' results. The Ubuntu PR
planner reserves 75 seconds for that selector setup and receipt job when
checking both wall time and the 5% aggregate budget. The manual Ubuntu run
does not perform these PR-only steps or include that allowance.

The lead job keeps the `all` label, seeds shared caches, and runs one-off
checks; ARM64 retains `native`. The other jobs use `shard-2` and `shard-3`.
Passed-test manifests keep `test-pass-v1-<os>-<label>` keys, but a module's
hash does not depend on its duration bin. Sharded lanes consume passing hashes
from all main labels when skipping cached work. Queue smoke does not use
the shard planner or store exact-SHA pass receipts.

Timeouts use recent successful hosted job timings (November 16, 2026), rounded
up from 1.4 times the larger combined main/PR duration. Combined shard time is
a conservative upper bound: the new job removes two setups, not test coverage.

| OS | Main core-1/core-2/integration (min) | PR core-1/core-2/integration (min) | Combined maximum (min) | Timeout (min) |
|---|---|---|---|---|
| Ubuntu | 11.40 / 10.77 / 11.83 | 8.50 / 8.75 / 9.22 | 34.00 | 48 |
| macOS | 14.73 / 12.30 / 14.33 | 12.70 / 11.80 / 15.13 | 41.37 | 59 |
| Windows | 15.13 / 12.63 / 10.17 | 10.10 / 9.50 / 11.63 | 37.93 | 54 |
| ARM64 (already one job) | 14.68 | 12.22 | 14.68 | 21 |

Baseline main run IDs: Ubuntu `43950284692`, macOS `43904396484`, Windows
`43950284545`, ARM64 `43950284595`; PR area run `43937892277`.
Main smoke run `43941593870` used package + benchmark minutes of
0.55 + 1.75 (Ubuntu), 1.13 + 2.58 (macOS), 0.78 + 3.08 (Windows);
the same PR used 0.47 + 1.58, 0.67 + 2.08, 0.90 + 2.65 respectively.
These smoke samples had warm dependency caches; their durations do not bound
a cold Pixi install after `pixi.lock` changes. PR smoke jobs cannot seed the
replacement main cache. All three combined smoke jobs therefore retain the
conservative **30-minute ceiling**, rather than the warm-cache-derived 4/6/6
minutes, until cold lockfile-change runs establish a safe tighter budget.

Per-test timing XML and the slowest 60 durations remain available on **every**
run, separately named by OS. Non-gating line coverage is collected on
nightly and manual runs, not PRs or merge groups; each report covers the
all-tier suite. Coverage mode follows the report's consumer:

- Ordinary full runs (macOS, Windows, Linux ARM64, Ubuntu balanced dispatches
  and dispatches off main) explicitly use `pyproject.toml`: plain line coverage
  with no per-test contexts and the `sysmon` core on Python 3.12+. Older Python
  versions fall back to the C tracer without contexts. The XML is published
  with test timings; no gate or selector consumes this line-coverage report.
  Real-data smoke coverage uses the same plain defaults.
- The trusted Ubuntu daily run and default full manual dispatch on exact
  `refs/heads/main` publish the Linux observation map. Only these runs use
  `.github/coverage-impact.ini`, `--cov-context=test` and the observations
  plugin. They retain the C tracer (`ctrace`), because `sysmon` cannot record
  per-test contexts, including inherited subprocess attribution. Their XML
  line report is still published alongside the selector data.

The routing regressions execute the coverage argument builder and check its
selected config, alongside the trusted-main export/upload guards. Changing
which runs publish observation maps must change both contracts together;
plain coverage must never be published as per-test selector evidence.
The default C tracer added 35–55% to a sampled subset's time locally, sysmon
about 5%; attribution is reserved for the runs whose selector data needs it.

`CLI package and benchmark smoke` runs the existing package-smoke and real-data
smoke benchmark commands sequentially in one job on each of the three x64 OSes.
It runs at release preflight and on demand. Steps stop at the first failure
so the run retains the original cause.
`tests/test_smoke_real_full.py` follows the benchmark in that same job: its
real-data fixture discovers the benchmark's prepared HG00096 inputs. Moving
the benchmark without this suite would silently skip six previously passing
Ubuntu real-tool tests. The suite is excluded from `test-ci`, requires its real
inputs in CI (`--ci-require-real-data`), and publishes separate per-OS timing
XML. Optional tool/cache-specific cases retain their existing skip rules.

Test preparation also avoids duplicate real-tool work. Tiny FASTA/faidx and
SAM/sorted-BAM/index inputs prepared by `tests/htslib_helpers.py` are shared
across workers/sessions in ignored `out/test-fixtures/`, keyed by input content,
builder source, lockfile and tool binary. Tests receive copies, never shared writable
inputs. Locking and a completion marker prevent partially built cache hits.
Complete entries need no lock; Pixi launch-command wrappers bypass caching and
still prepare inputs with the real tools.
This is a local content-addressed cache, not another Actions cache family.
The CI-policy tests' repository scans (the selector's import graph and the
test-input map) are shared by all worktrees in `$XDG_CACHE_HOME/wgsextract/repo-scan/`:
both scans use one entry per Python file, keyed by its repository path and
bytes, the scanner's source and the Python version. Before reusing a test's
inputs, the selector checks the entry's checksum and repeats its filesystem
queries in the current checkout. It rescans that file on a mismatch and
rebuilds the map from the files still present. Whole-folder
`pytest -n` runs scan the checkout once in the background while the workers
collect. Each version of the scan code has its own folder there. An hourly sweep
removes entries unused for 14 days and keeps the total under 512 MB. If a sandbox
blocks that folder, the scans stay in the checkout's
`out/test-fixtures/repo-scan/`. The selection scripts run without this cache in CI.
Large metadata-only stand-ins explicitly request sparse allocation on Windows;
plain `truncate()` otherwise allocated up to 64 GiB on NTFS. Their logical sizes
and memory-estimator assertions are unchanged.

The latest pre-change main runs reported these pytest durations:

| OS | Main run | Test step before |
|---|---|---|
| Windows | `43443418452` | 1,916.11 s (31m56s) |
| Ubuntu | `43443418355` | 1,076.50 s (17m56s) |
| macOS | `43443418134` | 1,413.57 s (23m33s) |

These are individual baselines, not 20-run medians. The targets in
#761 (reducing CLI test-step time) require PR measurements and a 20-run median;
the implementation PR reports the observed sample and any remaining gap.

PR area checks also accepts non-main target branches, so its routing can be
verified with a docs-only ready PR against the implementation branch before
the routing itself lands. Other main-only workflow triggers are unchanged.

## Landing checks

`main` lands through a merge queue whose only required status check is
`required`, a dependency summary in PR area checks. It runs for every ready PR, docs-only
included, and for every merge-queue group. It passes when routing succeeded
and every required job passed or was skipped by area routing; a failed or
cancelled job fails it in an otherwise active run. `!cancelled()` keeps it
reporting after failed dependencies while allowing whole-run cancellation to
stop the summary, compatible with #897 (cancellation-safe required gate).
Drafts cannot enter the queue and need no `required` result.
The landing validator rejects cancelled runs because GitHub counts a skipped
required check as passing.

| Event | Jobs `required` waits for | Not required |
|---|---|---|
| Ready pull request | routing, documentation freshness, changed Python lint, CI policy, selected CI Ubuntu checks, secret scan, native CLI smoke, package smoke (when routed), Pages checks, bugfix replay (when required), and the area gate covering selected macOS, Windows and ARM64 jobs | separate CodeQL and GUI workflows; release gates do not run |
| Merge-queue group | affected lint/type checks and policy checks, CLI import/collection and bounded Ubuntu/Windows smoke where routed, package smoke where routed, secret scan and existing lightweight area gates, plus exact-head PR replay evidence for non-exempt queued bugs | no bugfix replay; full OS suites run nightly and on release candidates |

On PRs, `required` checks the live bugfix policy and requires any routed replay
and `ready-gate` to pass. Auto-merge cannot bypass a failing selected OS job.
Routing/selection skips and valid self-certifications remain accepted by that
gate. The area gate does not depend on `required`, avoiding a dependency cycle.
Merge groups skip the area gate and retain the same smaller required set.
Nightly OS runs cover all paths without reusing a pass on the same SHA.
A job-level `needs:` summary in one workflow reports exactly once per run.
The queue's `merge_group` events ignore `paths:` filters, so routing uses the
group's `base_sha...head_sha` diff for ancillary lanes; Ubuntu retains full
test coverage even for docs-only groups.
When a queued PR is pushed to, dequeued or fails, GitHub deletes its
`gh-readonly-queue` ref and those of later groups, then rebuilds them. Each
queue run's `cancel-stale-queue` job (outside `required`, `actions: write` only
there, running the trusted base commit's script) cancels this workflow's still-active queue runs whose ref is gone,
never its own run and nothing when its own ref is missing; API errors are
warnings. The lost-runner observer likewise never retries a cancelled queue run
whose ref is gone.

Agents enqueue with `gh pr merge PR --squash --auto --match-head-commit SHA` after
every check, advisory ones included, is green, and don't update branches that
are merely BEHIND (see the [babysitting runbook](../.agents/skills/ci-pr-autopilot/SKILL.md)).
Wait for checks with a nonempty structured report rather than a fixed count:

```sh
set -o pipefail
gh pr checks "$PR" --watch --interval 90
gh pr checks "$PR" --json bucket,name,workflow,link | python scripts/pr_checks_ready.py --pr "$PR"
```

Agents do not hold a turn on `--watch`; they [hand the wait
over](developer_setup.md#agent-handoffs) with
`python scripts/agent_handoff_wait.py pr-checks "$PR" --issue N --then "validate checks"`
and run the last command when it ends.

The validator requires a passing `required` check (which includes the area-gate
verdict on PRs) and `changes` job from the same workflow run, with draft-fast
absent or skipped in that run. The area gate runs
only on non-draft PR events after all selected area jobs finish.
Routing uses `set -euo pipefail`; the final gate fails on a routing failure
or a missing completion output, rather than accepting an all-skipped matrix.
It rejects old draft-only passes/skips (including the gap before the ready
run registers), empty reports, and pending, failed, cancelled or unknown statuses
in the selected area run or other reported workflows. Reported checks are
verified against their latest matching workflow runs; unrelated and superseded
draft/label runs do not block a passing ready run. App check runs (linked as
`/runs/ID` rather than `/actions/runs/ID`) count only when the check-runs API
confirms the same repository, the PR head SHA, a completed success, neutral or
skipped conclusion, and an allow-listed app (CodeQL's
`github-advanced-security`); any other non-Actions check fails closed.
`--pr` is required: the validator reads the latest ready-for-review event and
current head from GitHub, then selects the newest non-draft area run for that
PR/head after the event and requires it to have completed successfully.
Run titles encode event action and
draft state so label-only runs are excluded. Earlier same-SHA ready runs cannot
satisfy a later ready transition; missing metadata and state changes fail closed.
Use `--repo OWNER/REPO` when running outside the repository checkout.
Verify the PR is non-draft, its head SHA has not changed, and check
reviews/threads and mergeability separately; enqueue with
`--squash --auto --match-head-commit`.
The readiness gate runs only on PRs before enqueueing, not on merge-group
commits. Queue runs need only the `required` set; their smaller matrix must not
be rejected for omitting the PR-only gate or advisory jobs.
See the [babysitting runbook](../.agents/skills/ci-pr-autopilot/SKILL.md) for the enqueueing policy.
This validator does not itself merge anything.

Auto-merge never enqueues a PR that conflicts with its base, and GitHub
doesn't say so (#1281; one such PR waited about three hours). After every main
push, every three hours and on manual dispatch, *Auto-merge conflict watch*
(`auto_merge_watch.yml`, one five-minute API-only job running
`scripts/ci_auto_merge_watch.py` from main) labels each open PR whose
auto-merge is enabled and whose mergeability is `CONFLICTING`
`auto-merge-blocked`, creating the label if needed, and comments asking the
author to merge the base branch. It comments before labelling, once per PR
head per blockage: a hidden marker in its comment names the head, and only a
marker newer than the label's last removal counts. So a failed run retries
without repeating the comment, while a new head that still conflicts, or a
conflict that returns after clearing, is announced again. One PR's API
failure doesn't stop the others; the run fails at the end. The label is removed
when the conflict is gone, auto-merge is turned off, or the PR closes or merges.
It waits for GitHub to compute an auto-merging PR's mergeability after a push
and leaves it alone if that stays unknown. `--dry-run` reports without changing anything.

Routing (`changes`) also runs `python3 scripts/release_notes.py check --base`,
the stdlib-only fragment check for CLI release notes and the desktop changelog,
so a PR adding only a fragment under `docs/release-notes/unreleased/` needs no
other runner. With the base (a PR merge commit's first parent, or the queue
group's base), it also fails a release (a change that adds a `vX.Y.Z.md` or
bumps the version) if fragments remain or the desktop changelog is missing
the release's dated entry.

### Owner batch PRs

Follow the [supervisor and issue queue rules](../AGENTS.md#supervisor-model-and-issue-queue)
for timing, slots and exceptions.

1. Keep one accumulator branch, `batch/<yyyymmdd-hhmm>`. After a topic
   passes focused tests, merge it into the accumulator with `git merge --no-ff`
   and resolve conflicts at that point. Before merging a bug topic, record the
   regression selector, the base and topic SHAs and the matching red and green
   logs. The hosted gate accepts matching assertion failures, not collection
   errors or timeouts. It supports Python, GUI Node or browser tests, Go daemon
   tests and supported tool tests under the [replay rules](#bugfix-redgreen-check-2290-2607).
   Go daemon tests can qualify without a Python or GUI red, but cannot excuse
   failures on head, crashed parent runs or timeouts. Accept a topic only when its handoff's
   `Wait handed to supervisor:` line is `none`; launch any other wait and
   resume the topic when it ends ([agent handoffs](developer_setup.md#agent-handoffs)).
2. Before opening the draft, run the [batch preflight](#batch-preflight),
   freshness checks and gitleaks. Repeat the preflight after the last fix
   and before readiness. Start the PR body with one line,
   `(AI): Closes #123, Closes #456`, repeating `Closes` for each issue whose
   acceptance criteria the batch meets. Use `Part of #N` for partial work.
   Include one row per bug with links to its red/green evidence: the hosted
   gate proves only one matching failure per PR. Put a fix that needs an
   exemption in a separate PR from testable fixes and follow the
   [exemption procedure](#bugfix-redgreen-check-2290-2607); the label is PR-wide.
   Open one draft PR and start a fresh accumulator from `main`. Post an `(AI):` comment
   on each included issue with the draft link and validation evidence.
3. Before readiness, copy each retained topic's commit subject and issue
   number into the PR body's `Topics` section. The squash commit uses the PR
   title and description. Keep closing keywords on the first line, not in
   `Topics`. Do not split routine batches into per-issue PRs, except to keep
   fixes needing an exemption separate from testable fixes.
4. Fix failures on the batch branch. If a topic breaks the batch and has no
   quick fix, revert its merge with `git revert -m 1` and defer dependent
   topics. Remove the affected closing references, red/green rows and `Topics`
   entries, update the affected issues, and carry the topics into the next
   batch once fixed. If the PR was already ready, return it to draft and
   rerun all checks after editing closing references. Undo a landed topic
   with a follow-up fix.

### Ready admission

The Free plan runs at most 20 hosted jobs at once and GitHub gives queued
jobs no priority, so a burst of ready PRs starves the merge queue (#1373).
Before `gh pr ready`, note the draft head and ensure `out/` exists. Launch
the following as one attached background command with a completion notification:

```sh
python scripts/ci_capacity.py --wait --pr N --timeout 7200 > out/ci-admission-N.log 2>&1
```

Keep the exit status and log with the [admission evidence](#admission-wait-evidence).
Transfer the wait to the supervisor and yield or do other eligible work. The
script owns the backoff; do not poll in model turns or chain `gh pr ready`
to the command.

The script reads PRs, workflow runs and jobs through `gh api` (read-only)
and exits 0 when admission is fine. A timeout, error or interruption leaves
the PR in draft. On exit 0, verify that the PR still has the recorded head
and is still a draft, and that no other admission intervened. Discard success
if any of those checks fails; get fresh evidence before acting.

The `priority` label, added to PRs from non-bot
collaborators with write access other than `theontho`, lets the named PR skip
the capacity gate. For other PRs, the gate exits 3 (hold) while any job for a
priority PR or any `merge_group` job is queued for a runner, or more than
`--max-ready` (default 6) ready-PR area matrices are in flight. Jobs already
running, possible future jobs, and a priority PR's merge queue entry alone
do not trigger a priority hold. Those rules and the merge queue are independent
of the macOS budget below. `--wait` polls with
exponential backoff, polling a last time at `--timeout` seconds; `--json`
prints the counts. The check reserves nothing: each supervisor waits until
its previous admission is visible before checking the next one. Concurrent
supervisors can overshoot `--max-ready` by at most one run each.

#### Admission wait evidence

Every `--wait` invocation writes local JSONL evidence to
`out/ci-admission.jsonl` (#2848): a synced request event before API calls,
then an admitted, timeout, error or interrupted event with a UTC timestamp
and monotonic elapsed seconds. The record includes a unique request token,
repository, ready/dispatch mode, PR number and the PR head SHA read at request
start (when available). A killed process leaves a pending request rather than
disappearing from the count. One-shot checks without `--wait` do not record
requests. This changes neither admission rules nor GitHub state.

Use `--admission-log PATH` for a per-run destination. For a persistent path
shared across worktrees, configure the local `config.toml` (or `--config PATH`):

```toml
[ci_admission]
log = "out/ci-admission.jsonl"
```

Relative configured paths resolve beside the config file; `~` is expanded.
Keep the log untracked and retain it when retiring a worktree, or choose a
shared destination outside disposable worktrees. Do not rely on an Actions
artifact alone: requests that never became runs would be missing.

The command prints `Admission request: TOKEN` to stderr, preserving JSON
stdout. After ready/dispatch produces a run, attach its ID explicitly:

```sh
python scripts/ci_admission.py --link-request TOKEN --run-id RUN_ID
python scripts/ci_admission.py --since 2026-12-01T00:00:00Z --until 2026-12-15T00:00:00Z
```

Both commands accept the same `--config` and `--admission-log` options. Linking
adds a local event, not an Actions change; operators must verify the run belongs
to the recorded repository/PR/head. Dispatch records have no PR head. A link
cannot turn a timeout into an admission or replace an existing different run.
The report groups requests by their request time in the half-open window,
counts admitted, timeout, error, interrupted and pending requests, and reports
nearest-rank pre-admission p50/p90 in seconds **among admitted requests only**
(null if none). `never_admitted` includes all other outcomes as observed when
the report runs; pending requests may still admit later. Do not treat their
wait as zero or mix these percentiles with runner-assignment waits. Local
records cover only operators using this command and retained logs; they cannot
reconstruct historical waits or automatic retries that bypass the precheck.

#### macOS runner budget

ARM64 macOS CI jobs use a single pinned image (`macos-26`) so there is one
runner pool and one image to maintain; pinned deployment targets keep
older-macOS support.

Before this admission check, complete the batch's local macOS certifications
as described above. Valid certificates remove those rows from the estimate;
they do not remove other operating systems or the ordinary `required` check.

With `--pr N`, the check estimates the PR's macOS fan-out from its exact
base/head diff: a regular CLI lane can use two slots, a CLI smoke lane one,
and standalone GUI, setup and native checks are counted separately. It adds
the new demand to actual queued and running macOS jobs in this repository
and to estimated fan-out from active workflows that have not listed those
jobs yet. Once the jobs appear, their actual states take over; a skipped Mac
branch uses no slots. Truncated or unavailable diffs reserve a conservative
forecast rather than assuming no Mac work. The default budget is five
(`--macos-slots`); a PR that by itself
needs more than five can start on an empty pool. A Linux-only PR does not wait
for macOS. Neither the shard planner nor its parallelism changes.

When adding a workflow that can use a Mac, give it a pending-job rule or
document why it is excluded. A policy test checks direct runners and local
reusable calls transitively. Before an unlisted Mac workflow exposes its jobs,
admission reserves one slot; workflows missing from the local checkout also
get that fallback because their runner is unknown.

A valid `local-ci/macos-arm64` status on the current head removes the regular
CLI macOS lane from the forecast, as it does from hosted PR area checks. The
check uses the existing writer verifier (same-repository head, unchanged base
verifier, latest successful exact-head status from a writer). It does not
credit missing, invalid or pending certificates or assume a pure move's
hosted guard is covered. A certificate posted after routing started does not
clear an active run's reservation before its Mac branch is listed. Separate
GUI, setup and native builds count unless each has its own valid status.
Prefer existing exact-head evidence or an immediately available native slot;
do not wait for a busy Mac or change the hosted fallback.

Stagger owner-triggered Mac work: run `python scripts/ci_capacity.py --wait
--dispatch-macos` immediately before dispatching a Mac-using workflow or
rerunning a release preflight. Dispatch one at a time and wait until it is
visible before admitting more work. This pre-dispatch check waits for the Mac
pool to drain, including pending fan-out; it does not wait on runs known to
omit Mac checks. Install Lab has a separate installer and app-test stage, so
an active direct Mac job may still have follow-up jobs pending. An aligner
benchmark reserves the Mac budget until its bench matrix is listed, since the
run API doesn't expose its runner, tier or parallelism inputs. An active Release
preflight also holds new Mac admissions between its tagged child dispatches.
For example:

```sh
python scripts/ci_capacity.py --wait --dispatch-macos &&
  gh workflow run macos_ci.yml --ref main
```

This is an operator-side check, not a workflow lock: separately triggered
jobs and collaborators can still arrive concurrently. For two weeks after
rollout, track ready-to-`required` p90, never-assigned Mac jobs and confirmed
selector misses. Roll back with `--macos-slots 0` for ready admissions and
stop using the dispatch precheck if it worsens waits without reducing
unassigned work; revert the change if gate or receipt coverage falls.

#### Fast path for collaborators

- **Review as a draft, ready when settled.** Drafts start no checks, and every
  push to a ready PR restarts the full matrix. Open the PR as a draft; Copilot
  reviews it then. After pushing fixes, comment **`/copilot-review`** to have
  the new head reviewed while it stays a draft. Mark it ready when you want
  the checks; if they fail, convert it back to draft before pushing several
  fixes (`gh pr ready N --undo`). This is advice, not a gate: you can still
  mark ready at any time, and `required` still needs the full matrix on the
  head that merges.

  The command works only for the PR's author, who must be a repository
  collaborator or organization member. It does nothing for a head Copilot
  already reviewed. `theontho` uses `gh pr edit N --add-reviewer @copilot`
  instead.
- **`priority`** is added to PRs from human collaborators with write,
  maintain, or admin access, except the agent account (`theontho`). It is
  added when you open, reopen, mark ready, or convert the PR to draft. You
  can remove it until the next of those events; pushes do not restore it.
  With it, you can ready your PR without waiting for agent capacity, and
  agents defer admission while your PR's CI jobs or its merge-group jobs are
  queued for a runner.
- Add **`hands-off`** if you want to handle everything yourself, including
  CI reruns. Add **`land-asap`** when you're done: owner-account agents may
  rerun cancelled or lost-runner jobs and enqueue your ready PR at the front once
  checks pass. `hands-off` takes precedence. Without `land-asap`, agents may
  only move your existing queue entry after you enable auto-merge or enqueue
  the PR yourself. Agents never push to, ready, or review-fix your PR.

To skip the hosted macOS lane, prepare the exact pushed head on a registered
Mac, then run `just certify --remote macos-arm64 --platform-only` from the
controller. Plain `just certify` on Apple silicon covers generic checks only. See
[Writer self-certification](#writer-self-certification) for setup and reference
requirements. Batch review fixes into one push to avoid rerunning the full
selected matrix after each fix.

## Cache plan

An API sample on 2026-11-13 reported **9.67 GB / 18 entries**; the immediately
following inventory had 24 entries (the API is not an atomic snapshot). Entries
were being evicted at the repository's 10 GB cap. Last-access times are available,
but the cache API does not expose historical hit rates. New shared cache actions
publish exact hit/miss and key in each job summary.

| Cache family | Before | After, per current lockfile (estimated) |
|---|---|---|
| Pixi | Overlapping default/dev/optional environment sets; the optional-tools archive alone was 1.07 GB in December | Four CLI OS/architecture sets plus separate Linux lint, policy and tool-only archives |
| npm | actions/setup-node could save PR-scoped duplicates | One download cache per OS/arch and package-lock hash (~0.1 GB total) |
| Cargo | The Tauri dependency cache plus a duplicate registry-download cache | Separate `tauri` installer and `tauri-check` dependency caches per OS/arch; no workspace crates or installers |
| CLI daemon | Exact daemon-tree key, seeded by nightly tests | Same key and nightly fallback; the serialized current-main warmer seeds Linux x64, macOS ARM64 and Windows x64 without running tests |
| Go inputs | No compiler reuse on daemon binary misses | Main-owned OS/arch/toolchain/module-keyed compiler and module inputs, opt-in only in CLI daemon setup; save after an actual successful build, never from tagged GUI release or fresh-setup callers |
| Chromium | Both complete npm lockfiles | Both locked playwright-core versions plus OS/arch, shared by GUI and node-only bug replay; full browser/library installation retained |
| mypy | One immutable cache entry per lint run | One per locked toolchain and typecheck configuration |
| hs38 reference | One main-owned Actions cache (~0.8 GB), keyed to the genome catalog | Not cached; CI downloads the pinned FASTA and prebuilt indexes from GitHub Releases |
| liftOver chain | A new run-id key on each download | One checksum key (<0.001 GB), main-only writes |
| apt | PR cold misses could save duplicates | Main-only writes (~0.1–0.3 GB) |
| PharmCAT reference | Up to two infrequently reused ~1 GB OS-specific entries | Not cached; leave space for the common tool environments |
| Test results (#915) | None | One small passed-hash manifest per OS test job, saved only when it learns new hashes |

The December inventory was already at **10.6 GB**, including 1.5 GB of
CodeQL overlay bases. The smaller optional-tools archive and shorter overlay
retention make room for npm and daemon caches without raising the limit.
Unused keys age out after seven days.

The **Actions cache hygiene** workflow runs daily on `main`. It removes a
stale Pixi lock key only after the current lock has a cache for the same
OS, architecture, Pixi version, scope, workspace path and cache archive version.
It preserves equivalent checkout line endings. It keeps the newest
CodeQL overlay base for each configuration plus any for the exact main tip,
and three passed-test cache generations for each suite on main and on each
PR. Other PR-ref keys and unknown families remain untouched. Preview the plan
in a manually dispatched `cache_hygiene.yml` run on `main`; set `apply` to delete.
The summary records
before and after repository cache bytes and the entries removed. Main moving
during the cleanup stops further deletes.

The shared OS suite downloads `hs38.fa.gz` from `v0.1.0` and its samtools
dictionary, `.fai` and `.gzi` from `ci-hs38-1`. It verifies both SHA-256 pins
in `scripts/ci_hs38.sh` before installing the files beside the bootstrap's
support data, then uses the indexes to read a region before running tests.
Updates to the installer invalidate passed-test hashes. CI does not rebuild
indexes or fall back to upstream mirrors.
To refresh the indexes, dispatch **Mirror reference genomes** with `ci_hs38`
enabled and a new `ci-hs38-N` release tag. The hosted job builds against the
pinned FASTA and publishes just the index bundle. Update the tag and archive
SHA-256 together; retain the old release for older CI revisions. Once this
change lands and older runs have finished, obsolete `hs38-v1-*` Actions
entries can be deleted without removing any other cache family.

The lead OS matrix job and the serialized current-main warmer seed each CLI
Pixi cache; other jobs restore that same set and install any missing optional environments without saving duplicate sets.
Pixi keys include the **whole lockfile hash**, pinned Pixi version, OS, architecture,
scope and workspace-path hash (Conda environments are not relocatable).
No prefix fallback restores an incompatible environment. GUI CI saves npm
downloads on `main` immediately after both locked installs. Node-only jobs
restore but do not seed the shared npm cache. A changed lockfile can reuse
downloads for the same OS and architecture; `npm ci` still verifies them
against the new lockfile. PRs never save these caches, even on a cold miss.

Every workflow installs Pixi through `.github/actions/setup-pixi`, which pins
the release executable by version, platform and SHA-256. Main seeds the
executable cache separately from the project environment; every consumer
checks the digest, and a cold download has bounded retries. The action
validator rejects direct `prefix-dev/setup-pixi` steps. Environment installs
stream output once per attempt and retry only recognized transient network
errors, at most twice, after 10 and 30 seconds. Each retry emits a workflow
warning. Hash mismatches, stale or unsatisfiable locks, missing packages (404),
disk-full errors and unknown failures stop immediately with Pixi's exit code.
Pixi retains its resumable install state between attempts; the environment
cache is saved only after all selected environments install successfully.
Pixi-binary-only build jobs pass `install: "false"` to skip project environment
caching. A binary-only Windows ARM64 job keeps the Pixi and vcpkg caches warm on a
schedule without starting native qualifications. The vcpkg bootstrap verifies
the native executable against its own digest and checks that its release tag
matches the pinned ports checkout. Manual mirror/bwa qualification jobs
and the Copilot setup use the same read-only CLI environment cache rather
than creating additional partial environment sets.
Release verification installs its immutable tag's environment without caching;
an unpublished old tag can predate today's local CI helper actions, so Pixi
comes from the run's own commit before the tag is checked out.

In `windows_arm64.yml`, `native-tests` runs the shared Python tests once per run,
including package rebuilds and manual qualification. The `qualify` matrix only builds
and checks its own recipe; until #2292 each of its 16 jobs repeated those tests.

The full CLI suite on native Windows ARM64 (#2952) runs daily on `main` at 09:03
UTC and on request:
`gh workflow run windows_arm64.yml --ref BRANCH -f full_suite=true`.
Add `-f tests='["tests/test_x.py"]'` to run only those files. It isn't a pull
request check and doesn't certify a PR head. It needs packages that passed the
`pipeline` job. That job publishes them as `windows-arm64-packages-<digest>`,
named after every file the builds and checks read, and the suite takes them from
any earlier run in this repository. When no run has published the current set in
the last 30 days, the same dispatch builds and qualifies it first.
`windows_arm64_tests.yml` then installs the packages with `install_candidate.ps1`,
adds the hash-pinned test tools in
`packaging/windows-arm64/python313-dev-wheels.txt`, and requires every program and
library in the environment to be ARM64 (PE machine `AA64`). It runs the `test-ci`
task's options with that Python in one job of about 30 minutes, and never uses the
win-64 lock. The job uploads `tests-windows-arm64-all`: the JUnit report, the PE
audit, the package manifest and `windows-arm64-receipt.json`, which lists every
skipped test with its reason. A Linux ARM64 or emulated x64 result never counts as
this evidence.

The desktop app's workflows and the Copilot setup install its toolchain through
`.github/actions/setup-gui`: Node and `npm ci`, and on request Rust, Tauri's
Linux libraries or the CLI's Python dependencies. It holds CI's only Node pin;
the validator rejects direct `actions/setup-node` steps. The installer jobs in
`gui-rust.yml` can build an older ref, so they replace that ref's
`.github/actions` with the run's own before using it. `gui-dev-setup.yml`
deliberately bypasses the action: it tests the app's own bootstrap on runners
without user tools.

CI Ubuntu, CI macOS, CI Windows and CI Linux ARM64 keep their own triggers,
concurrency groups and workflow names, but run the CLI suite through one
reusable workflow, `os_tests.yml`. Its `os` input selects the installer checks,
Windows imputation and vep-rs, and ARM64 checks; `reference: true` (Ubuntu and
macOS) adds the reference bootstrap and hs38 reference library. Each regular
matrix collects both tiers. Its lead job reports as `test-ubuntu / all`
on main and `ubuntu / test-ubuntu / all` in PR area checks (likewise macOS and
Windows); ARM64's single job is
`native-arm64 / native`. Each job uploads `tests-<os>-<label>`. The workflow has
no concurrency group of its own, so the OS calls in one run never cancel each
other.
The release-only package and benchmark workflow keeps its `smoke (OS)` jobs.
The `required` and `Ready PR area checks` names are unchanged.
Failure observation, red-main matching and flake-ledger retries use normalized
PR/main job names, including the shard label.

### Reading the Linux selection receipt

Ready PRs with hosted Ubuntu x64 pytest publish one versioned receipt per run
attempt, even when pytest is sharded. The artifact keeps the historical name
`test-selection-shadow` so nightly replay can read both formats. The receipt
records the tested Git tree and its PR and base parents, the legacy fallback
set, the enforced mode and selection before cache, and the observed pytest
outcome and per-file JUnit results. Certified and path-skipped lanes do not
produce a hosted receipt. Missing, skipped and cached results are not pass
observations.

The [CI consolidation audit (#1929)](https://github.com/WGSExtract/wgsextract-cli/issues/1929#issuecomment-7366471068)
found 52 observed test-file failures across 215 retained receipts. Decisive,
symbol, tight and wide each included 48, with no unique hits; the legacy safety
net included all 52. The line arm had no eligible comparisons.

The four advisory symbol omissions involved three files across three runs.
The legacy fallback selected all of them. The count is per file per run,
so one file appears twice:

| Run | Failing files omitted by the advisory selector | Why the legacy selection ran |
| --- | --- | --- |
| [45873363199](https://github.com/WGSExtract/wgsextract-cli/actions/runs/45873363199) | `test_ci_selection.py` | Test harness changed since the map was recorded |
| [46119657171](https://github.com/WGSExtract/wgsextract-cli/actions/runs/46119657171) | `test_command_certification.py` | Unmatched fixture metadata |
| [46124440862](https://github.com/WGSExtract/wgsextract-cli/actions/runs/46124440862) | `test_command_certification.py`, `test_ref_acmg_data.py` | Unmatched GUI inputs and an empty advisory selection |

None of these observations establishes a missed failure in the enforced
selection. The receipts alone do not identify what caused the failures.

Hosted PRs no longer recompute those advisory sets or run the advisory import probe. Nightly
no longer exports or scores an advisory line map. The retired offline
comparison tools have since been removed from `scripts/`; check out a
pre-removal revision in Git history (before
[CI sprawl pruning (#2654)](https://github.com/WGSExtract/wgsextract-cli/issues/2654))
if you need historical offline comparisons. Shared reporting and line-map steps cost
about 117 runner-minutes in the post-cutover sample; savings will be lower
because the receipt remains. No gating coverage is removed.

For the first two weeks after rollout, compare ready-to-`required` p90,
never-assigned macOS jobs and confirmed selector misses against the audit.
Revert the selector consolidation if its receipts or test gates lose coverage.
The [macOS runner budget](#macos-runner-budget) uses the same follow-up measures.

#### Linux symbol gate and daily failure replay

The symbol gate changes the regular Ubuntu PR pytest input, not the jobs,
certificates, other OS lanes, or merged-tree checks. The repository Actions
variable `CI_DISABLE_SYMBOL_SELECTION=true` restores legacy Linux selection
for newly started runs; rerun a job to apply it to an in-flight PR. A missing,
stale (over 48 hours), incompatible or unavailable map retains the existing
input and emits a warning. With a usable ancestor map, the gate adds tests
introduced or changed since recording and observed users of intervening
source changes. For an unobserved Python module, it also follows the static
import closure at the map commit and tested base, so tests of newly added
and deleted modules can still be selected. If an intervening module has no
resolvable test importers, or the drift includes an unobserved package
initializer, non-Python source, unresolved dynamic imports, interpreter
configuration changes or changed test harness inputs, the gate keeps the
legacy selection. A universal scope on a ready PR exercises the routed fast
fallback without cached passes (`universal-fast`); nightly still runs all tests.
The planner still selects the newline scanner for changed package Python and
the tool-contract scanner for changed command or CLI Python.
The gate's own PR runs the same planner against its synthetic merge tree
even if regular hosted pytest was certified. Normal single-job and sharded
Linux PR runs use that same planner; publishing the receipt does not run the
planner again.

Main pushes do not run the OS pytest suite. If the cron run is delayed or missing, run
`gh workflow run ubuntu_ci.yml --ref main` (leave `optional-tools-only` off).
Both triggers run the full regular suite without skipping from either result
cache. A passing run refreshes main's test cache and exports the Linux
observation map as a seven-day workflow artifact, separate from the
evictable Actions cache. These map-producing runs retain per-test contexts
and the C tracer; other full runs use the plain coverage mode described
above. Balanced dispatches and dispatches on other refs cannot publish that map.
The Ubuntu jobs and activation canary use a read-only Actions token to find
the latest compatible artifact from a successful scheduled or full manual
Ubuntu run on main. The artifact digest, run and attempt, source ancestry,
Pixi lock, Python version, and 48-hour freshness limit must all match.
Absent or incompatible artifacts leave the legacy selection in force.
The merge queue does not change its test selection based on this map.
Where the suite provides pytest node IDs, the failure replay reruns only those
cases; a collection error instead replays its one test module. It checks
first-parent trees in order since the last verified passing scheduled or full
manual run on `main`, requires a clean baseline and repeats the first matching
failure signature.
It will not automatically attribute skipped cases, a dependency-lock
change, unobserved trees or an unrelated shared-base failure. To open a
`ci-automation` miss, the first bad commit must map to a PR whose passing run
records an enforced symbol omission on the identical Git tree and PR head;
the legacy selection must have included the test. A receipt can come from an
earlier attempt of the same run when only failed jobs reran. Logs explain
unverified outcomes and the stable case marker deduplicates a confirmed miss
across nights.

The replay report uses schema 1 with a versioned `coverage` object. Its
`failures` manifest lists every observed failing file and case; `receipts`
records each case's failure signature, passing baseline, nightly head,
reproduced first-bad commit and Git tree, matching PR head/run, embedded
successful PR selection receipt, effective selector mode and `included`
boolean. `included` means membership in the effective PR selection, not
proof of local execution (cached passes may satisfy selected tests).
Cases without reproducible replay or matching selection evidence remain
unresolved. The derived `files` map distinguishes `confirmed-escape`,
`verified-non-escape` and `unresolved`: one confirmed omission establishes
a file escape; otherwise every observed failing case needs verified
inclusion to establish a non-escape. First-bad replay alone never clears a
file. Interrupted reports remain partial.

The nightly summary divides the number of distinct files with a confirmed
miss by the number of failing files observed that night. It reports a lower
bound when replay is incomplete and no rate when attribution is unavailable.
A replay can locate a first bad commit without finding a matching PR receipt,
so zero confirmed misses does not prove that every failure was covered.
The summary compares the unrounded fraction with the threshold (5% by
default). Exceeding it prints a warning and identifies the repository
variable to set. The summary does not change that variable or calculate a
rolling rate.

### Weekly selector evidence and record gaps

The efficiency comment on #764 names missing weeks in that issue's published
weekly CI series, starting at its first recognized Monday-to-Monday record.
It excludes the week being generated; it cannot inspect supervisors' local
`out/efficiency/` token/AIU files. Without a supervisor-supplied receipt it says
**Token data missing**. To carry a receipt when regenerating a week's report,
add `- Token/AIU evidence: https://...` to that week's published comment.

The same report publishes one dated row per scheduled Ubuntu nightly in the
previous completed UTC week, linking the nightly, replay artifact (when present)
and confirmed misses' PR selection receipts. Counts are distinct failing files
within a nightly, not deduplicated incidents across a rolling window. Missing,
expired or legacy artifacts without a denominator are **unavailable**, not zero.
Replay completion alone does not prove negative PR coverage: without complete
verified receipts, 0/N is a partial lower bound, not a measured zero. A measured
zero requires a nonzero failing-file denominator and verified inclusion for
every observed failing case. Mixed confirmed escapes and verified non-escapes
can also establish a measured rate when every failing file is resolved; N/N
with confirmed receipts remains measured. Missing or incompatible coverage
receipts retain lower-bound or unavailable states; 0/0 has no rate. The report
links both escape and non-escape PR selection receipts. These figures do not
change the nightly kill-switch calculation (confirmed files / observed failing
files, compared unrounded with the same threshold).

Reproduce the previous completed week's full report with
`python -m scripts.ci_efficiency_report --repository WGSExtract/wgsextract-cli --as-of 2026-12-19`.
The date fixes the window, not GitHub artifact retention or later comment edits.
On 2026-12-19 the 2026-12-07–2026-12-14 window contained seven scheduled Ubuntu
runs: two had legacy receipt lists without denominators and five had no available
replay report. The attributable rate for that window is **unavailable**, not a
measured zero. The [first nightly's artifact](https://github.com/WGSExtract/wgsextract-cli/actions/runs/47928829398/artifacts/16112151315)
and [second legacy artifact](https://github.com/WGSExtract/wgsextract-cli/actions/runs/49044651266/artifacts/16647811112)
are the denominator-less receipts. The four advisory omissions in 215 historical
selection receipts ran under legacy fallback and are **not confirmed escapes**;
see the [parent reconciliation](https://github.com/WGSExtract/wgsextract-cli/issues/2786#issuecomment-7828512241).

CI-1 hosted timing, recorded 2026-12-19: the successful
[PR routing step](https://github.com/WGSExtract/wgsextract-cli/actions/runs/50449772026/job/155665004365)
ran from 05:37:08 to 05:37:33 UTC (**25 seconds**, GitHub step timestamps).
This is one hosted observation, not a before/after savings measurement. The
router's `Route time` summary is instrumentation; local unit-test durations do
not establish hosted speedup.
