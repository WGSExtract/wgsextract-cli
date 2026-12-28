# Slop audit: verifier brief (devil's advocate)

A reader agent flagged code as slop. **Your job is to prove each flagged piece of code
is needed.** Only if you genuinely can't find a reason does it stay confirmed.
Read-only: do NOT change repository files. Your only write is your output file.

- Repo `/Users/mac/src/wgsextract-cli`, pinned commit **91da16305**. Read with
  `git -C /Users/mac/src/wgsextract-cli show 91da16305:PATH`; search with
  `git -C /Users/mac/src/wgsextract-cli grep -n PATTERN 91da16305 -- PATHSPEC`
  (searches every tracked file at that commit: code, configs, docs, workflows).
- Input: `out/slop-audit/findings/<ID>.json`. Catalog: `out/slop-audit/catalog.md`.

## For every finding, check all of these (imports are NOT the only callers)

- Python/Go/TS/JS importers and callers, including string-based ones: `getattr`,
  `importlib`, `__import__`, entry points, operation/command registries, plugin tables,
  dataclass/serialization field names, `__all__`, re-exports used by tests or GUI.
- Packaging and entry points: `pyproject.toml` (`[project.scripts]`, entry points),
  `pixi.toml` tasks, `justfile`, `Makefile`, `install.sh`/`uninstall.sh`, PowerShell,
  `packaging/`, `scripts/installlab`, `.github/workflows`, `.github/actions`, Dockerfiles.
- Cross-language callers: the Go daemon (`daemon/`) and GUI (`gui/`) calling CLI
  commands, Python ops by name, JSON schema/contract files, generated references,
  `config.toml` keys, environment variables, CLI flags and output formats users script
  against, MCP tool names, file formats on disk (persisted data compatibility).
- Public API: `wgsextract_cli.api` and anything documented in `docs/` or `site_src/`;
  other people install this package (PyPI-style) and fork the repo.
- Tests that exercise the code (a test-only caller of a "wrapper" may be the reason it
  exists — say so, but that alone doesn't make production code needed).
- Platform branches (Windows/macOS/Linux/ARM64), security hardening, privacy/offline
  defaults, consent, data-compatibility shims for data users already have on disk.
- For `duplicate-logic`: confirm the copies really do the same thing (differences in
  edge cases mean they are NOT duplicates).
- For `test-cannot-fail`: actually reason whether any code change could make it fail.
- For `bug: true` findings: try to show it's not a bug; if you can't, confirm it with a
  concrete failing scenario.

## Output

Write `out/slop-audit/verified/<ID>.json`: a list with one entry per input finding:

```json
[{"id": "<ID>-001", "verdict": "confirmed|needed|partial",
  "removable_lines": 10, "risk": "low|medium|high",
  "needed_because": "file:line evidence if needed/partial, else empty",
  "notes": "short", "bug_confirmed": null|true|false, "bug_scenario": "..."}]
```

Risk: `low` = internal, private, no external caller; `medium` = touches public-ish
surfaces, tests or cross-module behaviour; `high` = public API, persisted formats,
installers, CLI flags, platform/security code.

Reply with one line: `<ID>: confirmed C, partial P, needed N, bugs confirmed B`.
