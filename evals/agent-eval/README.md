# Agent Eval Suite (`wgsextract-cli`)

Deterministic eval harness built from recurring historical agent failures in `wgsextract-cli` (Pixi environments, wait handoffs, `agent-coord` lease sizing and test selection, privacy/env/PR metadata hooks, tool-launch/thread/test-smell guards, symlink/output-location paths, GUI/daemon checks, and CI policy/release-note rules).

## Quick start

Run all cases against the current checkout's `AGENTS.md`, `.agents/skills/`, and scripts:

```bash
python3 evals/agent-eval/run_eval.py --tag baseline --model gemini-4-carbon-high
```

Run a single case and keep its temp sandbox for inspection:

```bash
python3 evals/agent-eval/run_eval.py --tag debug --case pixi-delly-and-typecheck-env --keep-tmp
```

Compare two runs side by side:

```bash
python3 evals/agent-eval/run_eval.py --compare baseline final
```

## Layout

- `config.json` — default model, worker count, timeout, instruction files, skills directories, and optional `system_overlay.md`.
- `cases.json` — structured eval cases (`id`, `title`, `history_pattern`, `prompt`, `copy_from_repo`, `fixture_files`, `checks`).
- `run_eval.py` — stdlib-only Python 3.10+ runner that builds an isolated temp sandbox per case, runs `agy` in parallel, grades workspace files, command exit codes, Python assertions, and `agy` transcripts, and writes sanitized JSON results to `results/<tag>.json`.
- `results/` — saved scorecards (sanitized so no local user paths or secrets are stored).

## Iterating

1. Run `--tag baseline` before modifying `AGENTS.md`, `.agents/skills/`, or scripts.
2. Edit `AGENTS.md`, add/refine skills under `.agents/skills/`, or improve script error hints.
3. Re-run with `--tag iter1` (or `--tag final`) and compare with `--compare baseline iter1`.
4. Keep improvements generalizable; never hardcode case-specific answers.
