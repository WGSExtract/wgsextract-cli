---
name: wgse-dev-checks
description: Use when setting up environments, running tests/lint/typechecks/GUI/daemon checks, writing CLI code or tests, sizing agent-coord leases, or preparing release notes, PR bodies, and wait handoffs in wgsextract-cli.
---

# WGS Extract Developer Checks & Guardrails

Use this playbook alongside [AGENTS.md](../../../AGENTS.md), [gui/AGENTS.md](../../../gui/AGENTS.md), [developer setup](../../../docs/developer_setup.md), [output locations](../../../docs/standards/output-locations.md), and the [AI-isms ban list](../../../docs/ai-isms.md).

## 1. Pixi Environments & Typing

- Always install and run through locked Pixi:
  ```bash
  pixi install --locked -e dev
  pixi install --locked -e delly   # required for SV/CNV tests (test_structural.py, test_35_vcf_cnv_chrm)
  ```
- Run focused parallel pytest with loadgroup scheduling and temp output under `out/`:
  ```bash
  pixi run test -n auto --dist loadgroup --basetemp=out/pytest-tmp tests/test_structural.py
  ```
- Run only diff-affected tests against `origin/main`:
  ```bash
  pixi run python scripts/ci_run_tests.py --diff-base origin/main
  ```
- Run cross-platform strict mypy in `dev` (never `pixi run -e lint mypy`):
  ```bash
  pixi run typecheck
  # equivalent: pixi run --locked --no-install -e dev typecheck-platforms
  ```

## 2. `agent-coord` Lease Sizing & Benchmarks

| Workload | Label | Cores | Memory | Notes |
| --- | --- | ---: | ---: | --- |
| Lint (no typing) | `wgse lint` | 2 | `1G` | `just lint` |
| Cross-platform mypy | `wgse typecheck` | 3 | `3G` | Keep `>= 3G` even with warm cache |
| Focused pytest | `wgse focused pytest` | 2 | `2G` | Pass `--dist loadgroup --basetemp=out/...` |
| Full pytest (4 workers) | `wgse full pytest` | 4 | `6G` | `pixi run test-ci` (bump from `4G` after exit 137 OOM, or shard `--ci-shard=0/2`) |
| GUI lint/tests/browser | `wgse gui checks` | 2 | `3G` | Non-native builds |
| Generic PR certification | `wgse certify generic` | 4 | `8G` | Run `just certify --preflight` first |

- For paired timing runs (`scripts/bench_pair.py`), isolate benchmarks without blocking ordinary jobs:
  ```bash
  agent-coord run --cores 2 --mem 2G --exclusive-lock bench --headroom 2 \
    --label bench-pair -- pixi run --locked -e dev python scripts/bench_pair.py ...
  ```

## 3. CLI Code, Paths & Pre-Commit Guardrails

- **External tools:** Under `src/wgsextract_cli/`, launch tools via `wgsextract_cli.core.utils` (`run_command`, `popen`, `run_pipeline`) or `wgsextract_cli.core.process_registry` (`launch_program`, `managed_process`, `run_captured`) — never raw `subprocess.*` or `os.system`.
- **Threads:** Use `context_thread` or `ContextThreadPoolExecutor` from `wgsextract_cli.core.execution_context` — never `threading.Thread` or `concurrent.futures.ThreadPoolExecutor`.
- **Encoding:** Pass `encoding="utf-8"` to every text `open()`, `read_text()`, and `write_text()`.
- **Settings & privacy:** No new `os.environ`/`os.getenv` in `src/wgsextract_cli/` (`python scripts/check_env_settings.py`); use `config.toml` + CLI flags. Keep user home paths and private hostnames out of tracked files (`python scripts/check_machine_paths.py`).
- **Paths & symlinks:** Use `absolute_path` (preserves symlinks while collapsing `..`) and `append_suffix` (for `.vcf.gz.tbi`) from `wgsextract_cli.core.paths`, plus `input_stem` from `wgsextract_cli.core.ref_library.assets`. For default outputs beside a normalized input file, reuse `parent` directly when `parent.name.lower() in {"wgsev6", "wgse"}` (otherwise `parent / "WGSEv6"`), with reports under `reports/` and manifests under `manifests/`. When validating an output directory against an allowed root, resolve both `output_dir` and `allowed_root`, require `resolved_output.is_relative_to(resolved_root)` (raising `PermissionError` on escape—never silently fall back to `tmp/`), and return/create the validated directory.
- **Tests:** Avoid `scripts/test_smells.py` findings (`TS001` monkeypatching private `_name`, `TS002` whole-argv assertions, `TS003` wall-clock assertions). Every `tests/test_ci_*.py` file must set `CI_POLICY = True` at module level (`python -m scripts.ci_repository_paths`). Keep logs under `out/` or `tmp/`, never repo root.

## 4. Desktop (`gui/`) & Go Daemon (`daemon/`)

- Format Next UI before committing: `npm --prefix gui/next run format`
- Lint and test from a fresh worktree (generates shared server contracts before Next UI typechecks):
  ```bash
  just gui-lint
  just gui-test
  ```
- Go daemon tests (pass `-trimpath` on the command line, never in global `GOFLAGS`):
  ```bash
  (cd daemon && go test -trimpath ./...)
  ```
- Live UI layout/performance audit:
  ```bash
  npm --prefix gui/next run audit:ui -- --url http://127.0.0.1:8787
  ```
- Clean user-facing English strings in `gui/resources/BuiltinStrings/strings.en.toml` against [docs/ai-isms.md](../../../docs/ai-isms.md): no plumbing terms (`CLI`, `job server`, `runtime`, `bundle`, `recipe`, `illumina`, `ont`, op names like `call/small`), policy button text (`Run again offline`), emoji, `kit`/`DNA kit`, combined `GRCh37/hg19`, or marketing AI-isms.

## 5. Release Notes, PR Metadata & Wait Handoffs

- CLI release-note fragment: `docs/release-notes/unreleased/NUMBER-slug.md` with `## Changed | New | Fixes | Deprecated | Removed` and `- ` bullets; verify with `python scripts/release_notes.py check`.
- PR body check: start with `(AI):`, include a `Fixes`/`Refs #N` line, omit AI attribution trailers, and run `python -m scripts.ci_pr_metadata pr-body BODY --title TITLE --base origin/main`.
- Wait handoffs:
  ```bash
  python scripts/agent_handoff_wait.py run RUN_ID --issue N --then "fix failures or report green"
  python scripts/agent_handoff_wait.py systemd UNIT.service --host HOST --issue N --then "collect result"
  python scripts/agent_handoff_wait.py check --issue N
  ```
  Repeat both printed lines (`Wait handed to supervisor:` and `Resume when it ends:`) verbatim in the final reply and end the turn.
