# LLM code slop catalog

This is an auditor's checklist. The sources below document these patterns in AI-assisted code. None of the patterns proves AI authorship, and every one also appears in human code. Judge the code, not who wrote it.

Sources:
- [GitClear 2025, duplication and churn](https://www.gitclear.com/ai_assistant_code_quality_2025_research): cloned lines rose from 8.3% to 12.3% of changed lines between 2021 and 2024.
- [CodeRabbit, AI vs human PRs](https://www.coderabbit.ai/blog/state-of-ai-vs-human-code-generation-report): 10.83 findings per PR against 6.45.
- [CodeSmellEval](https://arxiv.org/html/2412.18989v2): broad excepts, simplifiable conditions.
- [Copilot-in-the-Loop](https://arxiv.org/html/2401.14176v2): smells in 14.8% of Copilot Python files.
- [Simon Willison on hallucinated code](https://simonwillison.net/2025/Mar/2/hallucinations-in-code/).
- Rule sets that target these patterns: [slop-check rules](https://github.com/tisankanj/slop-check/blob/HEAD/docs/rules.md), [KarpeSlop](https://github.com/CodeDeficient/KarpeSlop), [AI-SLOP Detector](https://github.com/flamehaven01/AI-SLOP-Detector).

Risk levels: **low** means private and internal with no outside caller. **medium** means it crosses modules, tests or behaviour. **high** means public API, persisted formats, installers, CLI flags, or platform or security code.

---

## 1. `test-cannot-fail`: tests that can't fail

Detect:
- Asserts on a value the test itself just set, or on what a mock was configured to return (`m.return_value = 3; assert f() == 3` when `f` is only `return m()`).
- `assert True`, `assert x == x`, `assert isinstance(fn(), str)` on a typed return, `assert CONSTANT == <its literal definition>`.
- No assertion and nothing that could raise; a `try:` / `except: pass` around the act.
- Tests that only check that something imports or exports.
- Tests that test the framework: argparse parses a flag, `json.dumps` round-trips, `dataclass` equality, React renders a `div`, Go `strings.Split` works.
- "Removed feature stays removed" checks (`assert not hasattr(mod, "old")`, `"--old-flag" not in help`) where nothing could plausibly bring the feature back.
- Exact-text snapshots of incidental wording or layout that test no behaviour.
- Parametrized cases that all exercise the same branch.

False-positive traps:
- Contract tests for machine-read output, file formats or CLI usage.
- Consent, privacy and network-default guards, which really can regress.
- Tests where an exception propagating from real code is the assertion.
- Helper functions that assert internally.
- `isinstance` used for narrowing before other asserts.

Risk: low. Tests only, but keep anything that caught a real regression.

## 2. `noop-wrapper`: wrappers that do nothing

Detect:
- A function or method whose body only calls one other function with the same arguments (`def get_x(a): return _get_x(a)`).
- A class with one method forwarding to another object.
- Re-export shims (`from .impl import *`; `X = other.X`) with no external consumer.
- Factories with one product, and interfaces or protocols with one implementation and one user.
- "Manager", "Helper" or "Service" layers that add nothing.
- TypeScript: `export const foo = (...a) => bar(...a)`. Go: one-method interfaces declared next to their only implementation.

False-positive traps:
- Public API surface, which other people import.
- Entry points and operation registries keyed by name.
- Seams kept for test monkeypatching (note them, but they are often legitimate).
- Platform dispatch.
- Lazy imports that keep startup time or optional dependencies down.
- Go interfaces used for fakes in tests.
- Re-exports kept for backwards compatibility of documented modules.

Risk: low to medium. High if the wrapper is public.

## 3. `redundant-comment`: comments that repeat the code

Detect:
- Narration (`# increment counter`, `// loop over items`).
- Docstrings that restate the signature ("Returns the name. Args: name (str): the name").
- Change-history notes in code (`# Changed X to Y`, `# Fixed: ...`, `# Updated per review`, `# NEW:`).
- Commented-out code, banner comments, and "This function does X" on a function named `do_x`.
- Emoji or marketing tone.
- AI-isms in user-facing text (this repo bans many in `docs/ai-isms.md`).

False-positive traps:
- Comments explaining *why*: an invariant, a bug or issue reference, a platform quirk, a security reason.
- License headers.
- Doc comments that tools render (public API docs, Go doc for exported identifiers).

Risk: low.

## 4. `unneeded-legacy`: legacy or compat support nobody needs

Detect:
- Backwards-compat aliases for names that were never released.
- Deprecated parameters "kept for compatibility" with no caller.
- Migrations for data formats that never shipped.
- Runtime or version checks for Python, Go or Node versions below the supported floor.
- Feature flags that are always on or always off.
- `try: import new except ImportError: import old` for old libraries that the dependency pin rules out.
- Dual code paths kept "just in case".

False-positive traps:
- Data users already have on disk: config, caches, libraries, manifests, older releases' outputs.
- CLI flags and command names users script against (check `docs/release-notes`).
- Documented deprecations with a removal schedule.
- Installer and uninstaller handling for older installs.

Risk: medium to high.

## 5. `impossible-case`: handling for cases that can't happen

Detect:
- Defensive `None` or type checks the type system already rules out.
- `isinstance` on typed parameters.
- `try/except` that re-raises unchanged or wraps for no reason; catch-all handlers that swallow errors (often also a **bug**).
- The same validation repeated at every layer.
- Fallback branches for enum values that can't occur.
- `if not items: return []` before a loop that already handles empty input.
- `default` / `else: raise` after an exhaustive match is fine; duplicates of it are not.
- Go: `if err != nil { return err }` around functions that never fail; nil checks on values constructed one line earlier.
- TypeScript: optional chaining on non-optional types; `as any` followed by checks.

False-positive traps:
- Trust boundaries: user input, files, network, subprocess output, JSON from the GUI or daemon, environment.
- Platform differences.
- Defence in depth for security and path safety.
- Graceful degradation that is documented behaviour.

Risk: low to medium. Removing a swallowing handler can change behaviour.

## 6. `duplicate-logic`: the same logic written several times

Detect:
- Near-identical helpers in different modules: path normalisation, size formatting, parsing, checksum, subprocess runners, retry loops, table rendering.
- Copy-pasted blocks with tiny edits.
- Duplicated constants or lists.
- Parallel implementations in Python, Go and TypeScript that drift (some are intentional contracts: check for parity tests).
- Duplicated test fixtures and helpers across test files.

False-positive traps:
- Intentional cross-language mirrors with parity tests (the Go daemon re-implementing Python policy is sometimes required).
- Copies that differ in edge cases.
- Frozen baselines kept on purpose (e.g. a fixture copy of an old scanner).

Risk: medium. Merging can change behaviour in edge cases.

## 7. `dead-code`: dead and unreachable code

Detect:
- Functions, classes, constants or modules with no caller anywhere: string lookups, configs, workflows, GUI, daemon, docs and entry points included.
- Branches after `return`; flags never set.
- Unused imports.
- Hallucinated APIs: calls to functions that don't exist (that is a **bug**).

Traps: dynamic loading, registries, `__all__`, public API, test-only helpers (say so).

Risk: low to medium.

## 8. `unused-param-or-var`

Detect: parameters never read, variables assigned and never used, return values ignored everywhere.

Traps: interface or protocol conformance, callback signatures, CLI argument namespaces.

Risk: low.

## 9. `over-engineering`

Detect:
- Config knobs nobody sets.
- Generic frameworks for one use.
- Elaborate retry or backoff for local operations.
- Abstract base classes with one subclass.
- Builder patterns for two fields.
- Excessive type casts, `# type: ignore`, `Any`, `cast()`.

Traps: real network retries, resource limits that are documented settings.

Risk: medium.

## 10. `debug-leftover`

Detect: `print` or `console.log` debugging, verbose logging of internals at info level, `time.sleep` "to be safe", TODO or placeholder stubs (`pass  # TODO implement`, `raise NotImplementedError` in shipped paths).

Traps: CLI output that is the product; deliberate polling intervals.

Risk: low.

## 11. `other`

Anything clearly slop that doesn't fit above. Explain it.

---

## Real bugs to report on the way (`bug: true`)

- Swallowed exceptions that turn failure into success.
- Duplicate definitions where a later one silently overrides an earlier one.
- Unreachable intended branches and inverted conditions.
- Resource leaks: unclosed files, processes or threads.
- Races, TOCTOU on paths, missing timeouts on subprocess or network calls.
- Calls to non-existent APIs.
- Wrong default values, off-by-one errors in ranges or coordinates.
- Security holes: path traversal, shell injection, secrets in logs.
