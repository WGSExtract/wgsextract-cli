# Read-set resolution contract fixtures

`resolution.json` is language-neutral input/output data for the pure resolver.
Both the Python and Go resolvers run these fixtures.
Read consumers use this contract for identity checks. Library discovery and
persistence use it for coupled read choices.

## File observations

Each file is an object with `path`, `role`, `family` and `origin` (`lab` or
`generated`). Optional `identity` is an observed same-file identifier; null
means identity is unknown, not proof of distinct files. Optional `availability`
is `available` (default), `missing` (including an unmounted drive), `online_only`
(a cloud placeholder), or `unknown`. `folder` supplies observed directory
identity explicitly for linked-folder cases. If omitted, derive it lexically
from the POSIX-style fixture path.

`extension` defaults to the longest recognised read-file suffix, matched
case-insensitively and returned in lowercase: `.fastq.gz`, `.fq.gz`, `.fastq.bgz`,
`.fq.bgz`, `.fastq.bgzf`, `.fq.bgzf`, `.fastq.bz2`, `.fq.bz2`,
`.fastq.ora`, `.fastq`, `.fq`, `.subreads.bam`, `.ccs.bam`, `.bam`, `.cram`, or `.sam`.
An unrecognised suffix (including stream names) gives an empty string. Dots in
sample names or mate markers are not part of the extension: `s.R1.fq` and
`s.R2.fq` both have `.fq`. These defaults do not access the filesystem. Returned
paths keep their original spelling.

The `family` key retains sample, run, lane and chunk distinctions and is supplied
by the inventory adapter. PR 3 must add shared filename-to-role/family fixtures
for Python, Go and the UI matcher before wiring those adapters. PR 1 does not
claim to validate filename parsing beyond this fixture extension default.

## Choices and exclusions

`saved` and `explicit` are optional `[r1_path, r2_path]` choices; null is an
absent slot. Adapters must omit `explicit` when neither per-run flag is supplied,
rather than passing an empty explicit override as a discovery request.
Paths must reference the file objects. Case-level `excluded`
lists catalogue exclusions: they filter inferred mates, not explicit inputs.
An empty saved choice, or a saved choice with every named file excluded, is
absent for selection. Discovery can select another set, or return `none` if no
eligible input remains. This applies to R1-only, R2-only and paired choices.

Removing saved R1 clears that slot and immediately resolves the surviving R2
as an anchor. A replacement pair, ambiguity, unavailable input or cross-folder
suggestion is reported on the first call, not only after saving. When no mate
or suggestion exists, `r1_excluded` explains the removal; a subsequent saved
R2-only choice instead reports `r1_missing`. A successful replacement is stable
across save/reload. The owner decided that removing R2 leaves R1-only: the
catalogue mutation clears the saved R2 slot, and the choice remains R1-only
after save/reload. `r2_excluded` covers a stale choice that still names an
excluded R2; the pure resolver does not rewrite that stale choice as intentional
single-end input.

Pairs are formed before alias handling. Equivalent complete pairs (both file
identities agree) merge, retaining the first original spelling. A partial R1
alias already used in a two-file choice (including an unavailable pair or
ambiguous mate candidates) is not a second read set. R2 files already
represented as pair members are not repeated as orphan choices. Unknown identity
never establishes alias equivalence between differently spelled paths.

## Results and diagnostics

Every `expected` object specifies `status`, `reason`, `warnings`, `selected`
(a path pair or null), `candidates` and `suggestions` (lists of path pairs).
The runner compares every field, including original file observations and choice
origin. Optional expected `origin` overrides the request-derived default when a
discarded saved choice falls back to `inferred` discovery.

`reason` is the status-determining cause. Non-blocking diagnostics for a usable
selected pair go in `warnings`, a tuple of codes in fixed sorted order, with no
duplicates. It is empty when none apply:

- `identity_unverified`: either file lacks an observed identity. Streams may
  legitimately lack identity; the pair remains usable, not rejected.
- `names_unverified`: the two supplied family keys differ, or the R1/R2 slots do not
  have corresponding `r1`/`r2` filename roles. Explicit/saved pairs
  remain usable; differing names are not proof of mismatched read content.

Both warnings may apply together, in the order above. Other statuses have no
pair warnings: their blocking reason or incomplete selection takes precedence.
Warnings do not change selected paths. Suggestions are not selected, validated
pairs and do not acquire these selected-pair warnings.

An R1 with only cross-folder matches remains usable as single-end and carries
suggestions separately, with an empty reason. `confirm_cross_folder` is a
reason only for `missing_mate`, not for a usable single-end input. Unanchored discovery can be ambiguous while retaining
those suggestions alongside incomplete candidates; it never selects the
suggested pair. Suggestions inherit their anchor's origin (even `explicit_run`),
which is not proof of user confirmation.

## Ordering and coverage

Inventory ordering is lexical by original path spelling. Anchored matches keep
that order after same-folder and same-extension preferences. Discovery lists
non-R2 choices by path first, then orphan R2 files by path. Suggestions follow
the originating non-R2 resolution order and then mate path order. Identity-based
deduplication retains the first equivalent choice; it does not re-sort results.
The runner checks candidate/suggestion order exactly, including a shuffled-input
case. Warning codes have their own sorted order, independent of file order.

Shared cases cover alias handling, all warning combinations, availability,
exclusions, duplicate mates, lane separation, precedence, generated-only inputs,
read-input kinds and invalid paired alignment inputs. Python-only tests also
check filesystem non-use, recognised extensions and arrival/save/restore
sequences; the resolution states are represented in the shared cases.

## Adapter matching and precedence

Exclusions compare exact path strings. Catalogue adapters must translate their
normalised path keys into the spelling of each candidate or saved path before
calling the resolver. An alias of an excluded file is not automatically excluded
by identity; adapters must list that spelling too if it is to be excluded.

Selection precedence is explicit choice, then saved choice, then discovered lab
files, then generated files only when no lab candidates remain. An unavailable
lab candidate still prevents fallback to generated files. Saved and explicit
anchors search all eligible inventory tiers and may use a generated mate.

Automatic ranking uses one shared order: lab tier, labelled R1 before
unlabelled, larger R1 size first, then original path as a stable tie-break.
Registration order and the newly added file have no special priority. Optional
`size` observations default to zero when unknown.

The owner approved retaining automatic catalogue defaults on 2026-12-28. All
ranking cases now run in both languages. Bare folder discovery still requires
a choice when several sets are eligible. Display counts include usable choices
in every origin tier, not just the tier used to infer a default.


`names.json` covers filename roles/families/extensions in Go, Python and the
app, and drives app pair grouping and Go companion metadata tests. Optional
`pair_stem` is the expected shared output stem when the row's `path` is supplied
as R1 and its optional `mate` is supplied as R2. These fields test output naming,
not inferred pairing: explicit mates may disagree with the filename observations.
By default, only opposite roles with identical family and a matching recognised,
nonempty extension use corrected precedence; other explicit pairs retain the old
R1-derived output stem. For example,
`s_R1_rep_1`/`s_R2_rep_1` and `s_R1_rep_2`/`s_R2_rep_2` keep distinct `s_rep_1`
and `s_rep_2` output stems. `s_R1.trimmed_val_1` paired with
`s_R2.trimmed_val_2` keeps `s.trimmed_val_1`; `1_001`/`2_001` keeps `_001`.
None of this changes content validation or explicit read selection.

There are two CLI-only output-naming exceptions. When both `--r1` and `--r2` are
present, `qc fastp` and `reads align` (including pet alignment) pass
`explicit_read_pair=True`. Matching numeric Trim Galore names such as
`run.R1.sample_1_val_1.fq.gz` / `run.R1.sample_2_val_2.fq.gz` then use the
R1-derived stem `run.R1.sample_val_1`, despite different primary families.
An optional three-digit chunk is retained. This applies only to `.fastq`, `.fq`
and their `.gz` forms, including scripted CLI invocations with both flags.
For `qc fastp --genome` and human or pet `reads align --genome` with neither
mate flag (nor `--input` for alignment), a saved or inferred numeric pair uses
that correction when legacy naming would remove an earlier R1/R2 run token
(`saved_read_pair=True`). Ordinary numeric names such as
`sample_1_val_1` / `sample_2_val_2` retain `sample_1_val`.
Literal pairs, other compressed suffixes, one-flag overrides,
and direct API/app calls retain their previous names.
The naming exceptions do not control discovery. `tests/test_explicit_trim_galore_outputs.py`
checks the naming rules, including the first run with no saved read paths;
`tests/test_saved_trim_galore_outputs.py` verifies sequential saved-pair fastp
publication preserves each run's reads, reports and manifest.
`tests/test_saved_align_outputs.py` checks saved human and pet alignments in both
mate orders, preserving RunA after RunB, existing files and read-group fields.

`output_names.json` tests the actual Python output-name consumers, including
`reads_stem` suffix stripping, through `fastp_stem` and `aligned_output_path`.
Each row supplies `r1` and `r2` filenames (or `null` for single-end input) and
the expected `pair_stem`. It covers distinct replicate names with unrecognised
extensions, corrected run collisions across recognised compressed FASTQ suffixes,
unchanged ordinary paired and single-end stems, and alternative numeric/explicit
mate spellings that share one output stem. Unlike the direct helper cases in `names.json`, these cases do
not assume the whole recognised extension has already been stripped.

The filename observation rules remain unchanged: A number directly after an R1/R2 token is a chunk (including
`s_R1_1` and `s_R1_2`); it must not turn two R1 files into a pair. A later numeric
mate after intervening sample text overrides an earlier run token. Trim Galore
repeats the mate after `_val_`, optionally preceded by a three-digit chunk.
`name_sets.json` tests discovery and saved-anchor resolution from these actual
names, including the ambiguous four-file chunk set. Catalogue ranking is still
tested separately in `ranking.json`; these cases do not change that policy.

In `name_sets.json`, `pairs` lists zero-based `[R1, R2]` file indices for
unanchored discovery, Go companion links and desktop groups, in either input
order. `anchor` is the expected mate index when the first file is saved as R1;
if omitted, that saved choice stays single-end. `status` describes the whole
inventory, so two independent runs can have two pairs but no single selection.

For discovery only, `sample_1_val_1` and `sample_2_val_2` can form a second
kind of match. Count all numeric spellings within one folder, run and optional
three-digit chunk before pairing. Require exactly two files, opposite roles,
matching repeats and the same recognised FASTQ suffix. A third spelling or a
duplicate rules out this match. Literal pairs such as `patient_1_val_1` and
`patient_1_val_2` still use the original family, even in a mixed set. This does
not change individual filename observations, anchored choices, warnings or
output stems.

Add Genome only joins numeric repeats assigned to the same destination. It
registers R2 before R1 when both are pending, since saving R1 alone creates a
single-end default. A later, separate registration must respect that choice.
The app counts case variants as competitors but still requires an exact
sample spelling to group two files.
