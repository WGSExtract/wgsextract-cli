# Read-set resolution contract fixtures

`resolution.json` is language-neutral input/output data for the pure resolver.
PR 1 runs it in Python; the native library migration will add a Go runner.
No production caller uses this contract yet.

Each file is an object with `path`, `role`, `family` and `origin` (`lab` or
`generated`). Optional `identity` is an observed same-file identifier; null
means identity is unknown, not proof of distinct files. Optional `availability`
is `available` (default), `missing` (including an unmounted drive), `online_only`
(a cloud placeholder), or `unknown`. `folder` supplies observed directory
identity explicitly for linked-folder cases. If omitted, derive it lexically
from the POSIX-style fixture path. `extension` defaults to all path suffixes.
These defaults do not access the filesystem. Returned paths keep their spelling.

`saved` and `explicit` are optional `[r1_path, r2_path]` choices; null is an
absent slot. Paths must reference the file objects. Case-level `excluded`
lists catalogue exclusions: they filter inferred mates, not explicit inputs.
An empty saved choice, or a saved choice with every named file excluded, is
absent for selection. Discovery can select another set, or return `none` if no
eligible input remains. This applies to R1-only, R2-only and paired choices.

Every `expected` object specifies `status`, `reason`, `selected` (a path pair
or null), `candidates` and `suggestions` (lists of path pairs). The runner
compares every field and checks choice origin and original file observations,
including identity and availability. Optional expected `origin` overrides the
request-derived default when a discarded saved choice falls back to `inferred`
discovery. A suggestion does not prevent an R1-only
choice from remaining single-end. Removed saved R1 is cleared in the result;
`r2_excluded` records the unresolved removed-R2 decision without declaring an
intentional single-end choice. Ambiguous discovery keeps cross-folder matches
in `suggestions`, separate from its incomplete `candidates`; it does not select
the suggested pair. Suggestions keep their anchor's origin, which is not proof
of user confirmation.

The shared cases include aliases, identity observations, unavailable inputs,
exclusions, duplicate mates, lane separation, precedence and read-input kinds.
Python-only tests exercise filesystem non-use and a multi-step arrival/restore
sequence; their individual resolution states are also in the shared cases.

The `family` key retains sample, run, lane and chunk distinctions and is supplied
by the inventory adapter. PR 3 must add shared filename-to-role/family fixtures
for Python, Go and the UI matcher before wiring those adapters. PR 1 does not
claim to validate filename parsing. Diagnostic improvements for unknown file
identity or mismatched saved names remain separate review notes; these fixtures
currently assert the existing reason values rather than inventing a policy.
