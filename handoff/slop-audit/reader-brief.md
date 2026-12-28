# Slop audit: reader brief

You audit a slice of the WGS Extract repository for LLM-style junk ("slop").
Read-only: do NOT change any repository file. Your only write is your output file.

- Repo: `/Users/mac/src/wgsextract-cli`. Read code from the pinned commit only:
  `git -C /Users/mac/src/wgsextract-cli show 91da16305:PATH` (pipe through `sed -n 'A,Bp'`
  or `nl -ba` for line numbers). Line numbers you report are lines at 91da16305.
- Catalog: `/Users/mac/src/wgsextract-cli/out/slop-audit/catalog.md`. Read it first.
- Your shard: `out/slop-audit/shards/<ID>.json` = list of `{file, lines}`.

## Rules

1. **Read every file in your shard in full, every line.** No sampling, no skimming,
   no "the rest looks similar". If a file is huge, read it in 400-line chunks until done.
   At the end, list each file with the last line number you read (must equal its length).
2. Judge each candidate against the catalog. Typical categories (use catalog ids if it
   defines them): `test-cannot-fail`, `noop-wrapper`, `redundant-comment`,
   `unneeded-legacy`, `impossible-case`, `duplicate-logic`, `dead-code`,
   `unused-param-or-var`, `over-engineering`, `debug-leftover`, `other`.
3. Be concrete: exact `start_line`–`end_line`, how many lines could go
   (`removable_lines`, net, after any replacement), and why.
4. For `duplicate-logic`, name every other copy you know of (`file:line`), even outside
   your shard if you spotted it by grep. One finding per duplicate group from your side.
5. Do a quick plausibility check (grep the repo for callers) but don't over-invest:
   a separate verifier will try hard to prove each finding is needed.
6. **Real bugs:** if you notice an actual defect (wrong logic, unreachable intended branch,
   swallowed error that hides failure, race, resource leak, security hole), report it with
   `"bug": true` and severity, even if it isn't slop.
7. Comments: only flag comments that merely restate the next line(s) or are stale/changelog
   notes. Comments explaining *why* are not slop.

## Output

Write `out/slop-audit/findings/<ID>.json`:

```json
{"shard": "<ID>", "files_read": [{"file": "...", "lines": 812, "read_to": 812}],
 "findings": [
  {"id": "<ID>-001", "category": "noop-wrapper", "file": "src/x.py",
   "start_line": 40, "end_line": 52, "removable_lines": 10,
   "symbol": "def load_thing", "summary": "one-line",
   "evidence": "why it is slop, quoting the key line(s)",
   "action": "delete|inline|merge|simplify",
   "also_at": ["src/y.py:88"], "risk_guess": "low|medium|high",
   "bug": false, "bug_severity": null}
 ]}
```

Reply with one line: `<ID>: files N, lines L, findings F, bugs B`.
