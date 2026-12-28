# Read-set resolution contract fixtures

`resolution.json` is language-neutral input/output data for the pure resolver.
PR 1 runs it in Python; the native library migration will add a Go runner.
No production caller uses this contract yet.

Each `files` row is `[original_path, role, family_key, origin]`. The family
key retains sample, run, lane and chunk distinctions; it is supplied by the
inventory adapter, not parsed by this resolver. The fixture runner derives
folder and extension from the path. Files default to observed `available`.
`lab` and `generated` are eligibility tiers, not quality rankings.

`saved` and `explicit` are optional `[r1_path, r2_path]` choices; null is an
absent slot. `status` is required. `selected`, when present, names the exact
original path spellings returned; `suggestions` is the expected count of
cross-folder choices requiring confirmation. Additional Python tests cover
identity observations, unavailable/cloud-placeholder paths, exclusions and
streams without opening or creating the inputs. Filesystem probes belong in
later adapters, not the pure function.
