# Slop audit: bug triage brief (adversarial)

Earlier agents claimed the bugs listed in your batch file. Most such claims are wrong:
they misread the code, ignore a guard elsewhere, or describe a style issue. Your job
is to **refute** each claim. Keep a bug only if you can show a concrete failing
scenario. Read-only: change no repository files; your only write is your output file.

- Repo `/Users/mac/src/wgsextract-cli`, pinned commit **91da16305**. Read code with
  `git -C /Users/mac/src/wgsextract-cli show 91da16305:PATH`; search with
  `git -C /Users/mac/src/wgsextract-cli grep -n PAT 91da16305 -- SPEC`.
- Input: `out/slop-audit/bugs/batch-NN.json` (fields: id, file, start, end, summary,
  bug_severity, bug_scenario).

For each claim:
1. Read the code and its callers and guards (validation upstream, types, invariants,
   tests that pin the behaviour).
2. Try to construct an input or sequence that triggers wrong behaviour **reachable
   from a real entry point** (CLI command, API, daemon route, GUI action, script run
   in CI). If it's only reachable by calling a private function with impossible
   arguments, it's not a bug.
3. Verdict:
   - `real`: reachable; describe the trigger and impact in two sentences.
   - `latent`: wrong code, but no current caller reaches it.
   - `not-a-bug`: give the reason.
   - `duplicate`: the same root cause as another id; name that id.
4. Severity for `real`:
   - `high`: data loss or corruption, wrong scientific result, security or privacy
     violation, or a crash on a common path.
   - `medium`: a wrong result or crash on an uncommon path, or a resource leak.
   - `low`: cosmetic, or a misleading message.
   You may run a tiny local Python snippet that imports the module to confirm. Never
   run the test suite or anything heavy.

Write `out/slop-audit/bugs/verdict-NN.json`:
`[{"id","verdict","severity","trigger","impact","fix_hint","duplicate_of"}]`, one entry
per input claim. Reply with one line: `batch NN: real R (high H), latent L, not-a-bug N`.
