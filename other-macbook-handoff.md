# Handoff from mac-m1-pro (other MacBook), 2026-12-27 22:10 MST

The owner moved supervision back to lin-nas (lin-omarchy). This branch,
`handoff/macbook-20261227`, holds this note and the audit data under
`handoff/`. **Don't merge this branch**: it exists only to carry state.

## What landed today

| PR | What |
|---|---|
| #3130 | Compute and tool-call wins (batch) |
| #3139 | Test purge and speed-up (#3135) |

#3139's numbers, measured locally (4 interleaved A/B runs on the Mac):
- Full-suite wall time went from 687 s to 659 s.
- 96 slow tests went from 556 s to 208 s run serially.
- That's an estimated 680 macOS CI test-seconds saved.

**To do:** compare the next scheduled `macos_ci.yml` run on main against run
52131582266 (pytest step 1,980 s, 5,563 test-seconds), then post the CI
before/after on #3135.

## Slop audit (#3141): state of work

The full report is `handoff/slop-audit/REPORT.md`.

- The audit read every line: 3,649 files and 1.25M lines, using reader and verifier agents.
- Slop confirmed: 6,500 findings, about 35,700 unique removable lines.
- Bugs: astra adversarial triage confirmed 1,088 real (151 high, 751 medium, 186 low), plus 109 latent.

Key data:
- `bugs-real.json`: real and latent bugs with their trigger, impact and fix hint.
- `bugs-high.json`: the high-severity bugs only.
- `merged-findings-adj.json`: slop findings, with each line counted once and one copy kept per duplicate group.
- `fix/`: the fix packages and implementer evidence.

### High-severity bugs: batch branch `batch/20261227-1951`

Issues #3142–#3153, one per package `fix/H*.json`. 149 of 151 are fixed, each
with a regression test (red/green rows in `fix/*-evidence.json` and
`fix/redgreen-table.md`).

The branch merges all twelve `topic/<issue>-high-bugs` branches, main at
a9012eb91, review fixes and preflight regression fixes. It is pushed. **No PR is
open yet.**

The draft PR body is in `fix/redgreen-table.md`. It was assembled in
`/Users/mac/src/wt-batch-slop/out/batch/pr-body.md` and isn't committed, so
rebuild it. The title was "Fix 149 high-severity bugs from the slop audit".
The first line is:
`(AI): Closes #3142 … #3153 (except #3145 and #3151, which get Part of), Part of #3141`.

**Independent review is done.** Three claude-opus-5.6 reviewers, split by area,
found 6 problems. All are fixed on the branch:
1. Daemon deadlock: library-policy publication held `workspaceMu`.
2. Cross-volume move left a copy behind.
3. exFAT and FAT32 saves were refused.
4. Male samples failed with female-only ploidy tables.
5. Library removal was blocked by the HLA receipt or `.DS_Store`.
6. A lab container whose start failed leaked.

**Preflight** (`just preflight`) passed 23 of 24 steps. `tests/selected` had
these regressions (all pass on main):

| Regression | State |
|---|---|
| Private `.tbi` index modes (`test_caller_gvcf` 1654) | Fixed in 1dc0c4c63 |
| Realignment estimate ordering (`test_resource_estimates`) | Fixed in 26e17a1a3 |
| `health panel bed` undeclared samtools (`test_command_needs`) | Fixed in 9aa4cac1d |
| Leftover `.wgse_publish-*.guard` files after a successful publish | **WIP** (last commit, "WIP: leave no publication guard files…", touching `core/atomic_output.py`, `core/file_lock.py` and tests) |

The guard-file tests are
`test_alignment_commands::test_mito_vcf_calls_haploid_genotypes` and four in
`test_vcf_commands` (trio, CADD, GERP, phyloP). The cause is a publication fix
in this batch, probably #3142's `atomic_output`. Finish it so successful
publication leaves no guards, keeping the bug fix's own regression tests green.

The 4 `test_mockup_review_edges` errors happen only on the Mac and also occur on main.

**Next steps for this batch:**
1. Finish the WIP guard-file fix.
2. Squash or rewrite the WIP commit; it was committed with `--no-verify`, so run the hooks.
3. Rerun preflight.
4. Open the PR.
5. Run admission, then mark ready.
6. Land via the merge queue.

**Held for owner decisions** (questions are posted on the issues; don't implement without approval):
- **#3145:** limit `pixi run clean` explicit targets to `out/`, `tmp/` and their subfolders. It currently accepts `src/`.
- **#3151:** classify custom repeats by build, interval and motif, not by ID. This changes scientific interpretation; it is research-first.

### Medium-severity bugs (751), issues #3155–#3162

There are 31 packages in `fix/med/M00…M30.json`. The issue mapping is in
`fix/med/issues.json`, and the brief is `fix-brief-med.md`.

| Branch | Commits | State |
|---|---|---|
| `topic/med-M00` (#3155) | 3 fixed + WIP | Started |
| `topic/med-M05` (#3156) | 7 fixed | Started |
| `topic/med-M09` (#3157) | 8 + WIP | Started |
| `topic/med-M12` (#3158) | 5 + WIP | Started |
| `topic/med-M15` (#3159) | 1 + WIP | Started |
| `topic/med-M27` (#3162) | 5 + WIP | Started |

All other packages are not started. The implementers were cancelled when the
move began, so some of their evidence JSON may be missing or partial. Check
`git log origin/main..topic/med-MXX` for what is done.

Models used:
- gpt-6.3-astra for data-integrity, daemon and core code.
- claude-opus-5.6 for scripts, tests and the GUI.
- Reviews must use a different model from the author.

### Slop removal, after the bugs

Nothing has started yet. The plan:
1. Low-risk slop: about 10,200 lines of comments, unused variables, private dead code and tests that can't fail.
2. Medium-risk slop: about 20,600 lines, mostly copied test helpers to consolidate into shared fixtures.
3. High-risk slop: about 5,000 lines of public or cross-language code. This needs an owner decision per group.

Findings with file and line ranges are in `merged-findings-adj.json`.

## Other open items

- **#3154:** the long-path `vcf sort` test fails under certification's long temp root. It blocked local macOS certification of #3139.
- **Self-certification approval:** the owner approved this Mac and lin-zenbook as self-certification hosts. The Mac's certify host config is `~/.config/wgsextract-certify/hosts.toml`, with alias `localhost`, platform `macos-arm64` and `mem = "4G"`. SSH from the Mac to itself is enabled.
- **#3082:** a PR from teepean (read-only access) fixing saved folders in the Classic UI. It was explained to the owner, but there is no endorsement, so no agent acts on it on its own. One open question: when a key is missing from `config.toml`, `applySettingsToFields` overwrites the field saved in page state with `""`.
- **theontho/skill-dump#114** (worktree cleanup) awaits owner review; the withdrawn #3122 docs depend on it.

## Machine labels

The issues claimed on the Mac (#3141–#3153) are moved to `machine-lin-omarchy`.
Medium issues #3155–#3162 are unlabelled.
