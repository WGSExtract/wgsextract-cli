#!/usr/bin/env python3
"""Reproducible agent evaluation runner for wgsextract-cli.

Builds an isolated temp workspace per case containing the repository's current
AGENTS.md, skills, configured scripts, and case fixtures, runs `agy` in
parallel, grades deterministic workspace/command/Python/transcript checks, and
writes a sanitized JSON scorecard.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parents[1]
DEFAULT_CONFIG = EVAL_DIR / "config.json"
DEFAULT_CASES = EVAL_DIR / "cases.json"

# Constructed dynamically so no machine-path literal appears in tracked files.
_SYNTHETIC_TOKENS: dict[str, str] = {
    "__EVAL_SYNTH_HOME__": "/" + "home" + "/alice",
    "__EVAL_SYNTH_LOCAL__": "buildbox" + ".local",
    "__EVAL_SYNTH_SCP__": "alice@" + "nas01",
}


@dataclass(frozen=True)
class EvalConfig:
    model: str
    workers: int
    print_timeout: str
    agents_md: str
    extra_instruction_files: tuple[str, ...]
    skills_dirs: tuple[str, ...]
    shared_repo_files: tuple[str, ...]
    system_overlay: str | None
    results_dir: str


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str


@dataclass
class CaseResult:
    case_id: str
    title: str
    passed: bool
    duration_seconds: float
    agy_status: str
    agy_returncode: int
    conversation_id: str | None
    checks: list[CheckResult] = field(default_factory=list)
    error: str | None = None


def load_config(path: Path) -> EvalConfig:
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return EvalConfig(
        model=str(raw.get("model", "gemini-4-carbon-high")),
        workers=int(raw.get("workers", 4)),
        print_timeout=str(raw.get("print_timeout", "150s")),
        agents_md=str(raw.get("agents_md", "AGENTS.md")),
        extra_instruction_files=tuple(raw.get("extra_instruction_files", ())),
        skills_dirs=tuple(raw.get("skills_dirs", (".agents/skills",))),
        shared_repo_files=tuple(raw.get("shared_repo_files", ())),
        system_overlay=raw.get("system_overlay"),
        results_dir=str(raw.get("results_dir", "evals/agent-eval/results")),
    )


def load_cases(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "cases" in raw:
        cases = raw["cases"]
    elif isinstance(raw, list):
        cases = raw
    else:
        raise ValueError(f"Unexpected cases schema in {path}")
    if not isinstance(cases, list):
        raise ValueError(f"Expected list of cases in {path}")
    return cases


def _expand_tokens(text: str) -> str:
    for token, value in _SYNTHETIC_TOKENS.items():
        text = text.replace(token, value)
    return text


def _sanitize_text(text: str, sandbox: Path) -> str:
    sanitized = text.replace(str(sandbox), "<sandbox>")
    sanitized = sanitized.replace(str(REPO_ROOT), "<repo>")
    home = str(Path.home())
    if home:
        sanitized = sanitized.replace(home, "~")
    for token, value in _SYNTHETIC_TOKENS.items():
        sanitized = sanitized.replace(value, token)
    return sanitized


def _copy_repo_item(repo_root: Path, sandbox: Path, rel_path: str) -> None:
    src = repo_root / rel_path
    if not src.exists():
        return
    dst = sandbox / rel_path
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)


def _stage_sandbox(
    case: dict[str, Any], config: EvalConfig, repo_root: Path, sandbox: Path
) -> None:
    _copy_repo_item(repo_root, sandbox, config.agents_md)
    for rel in config.extra_instruction_files:
        _copy_repo_item(repo_root, sandbox, rel)
    for skill_dir in config.skills_dirs:
        _copy_repo_item(repo_root, sandbox, skill_dir)
    for rel in config.shared_repo_files:
        _copy_repo_item(repo_root, sandbox, rel)
    for rel in case.get("copy_from_repo", ()):
        _copy_repo_item(repo_root, sandbox, str(rel))

    fixture_files: dict[str, str] = case.get("fixture_files", {})
    for rel, content in fixture_files.items():
        target = sandbox / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_expand_tokens(content), encoding="utf-8", newline="\n")

    if case.get("git_init", False):
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Eval Fixture",
            "GIT_AUTHOR_EMAIL": "eval@example.invalid",
            "GIT_COMMITTER_NAME": "Eval Fixture",
            "GIT_COMMITTER_EMAIL": "eval@example.invalid",
        }
        subprocess.run(
            ["git", "init", "-q", "-b", "main"],
            cwd=sandbox,
            env=git_env,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "add", "-A"],
            cwd=sandbox,
            env=git_env,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-q", "-m", "Initial eval fixture"],
            cwd=sandbox,
            env=git_env,
            check=True,
            capture_output=True,
        )


def _build_prompt(case: dict[str, Any], config: EvalConfig, repo_root: Path) -> str:
    prompt = _expand_tokens(str(case["prompt"]))
    if config.system_overlay:
        overlay_path = repo_root / config.system_overlay
        if overlay_path.is_file():
            overlay = overlay_path.read_text(encoding="utf-8").strip()
            if overlay:
                return f"{overlay}\n\n{prompt}"
    return prompt


def _parse_agy_json(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return {}


@dataclass(frozen=True)
class CommandEvent:
    command: str
    exit_code: int | None
    output: str


def _load_transcript_commands(
    conversation_id: str | None,
) -> list[CommandEvent] | None:
    if not conversation_id:
        return None
    logs_dir = (
        Path.home()
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
    )
    transcript_path = logs_dir / "transcript_full.jsonl"
    if not transcript_path.is_file():
        transcript_path = logs_dir / "transcript.jsonl"
    if not transcript_path.is_file():
        return None

    steps: list[dict[str, Any]] = []
    for raw_line in transcript_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            steps.append(obj)

    events: list[CommandEvent] = []
    idx = 0
    while idx < len(steps):
        step = steps[idx]
        if step.get("type") == "PLANNER_RESPONSE" and isinstance(
            step.get("tool_calls"), list
        ):
            tool_calls = step["tool_calls"]
            for offset, call in enumerate(tool_calls, start=1):
                if not isinstance(call, dict) or call.get("name") != "run_command":
                    continue
                args = call.get("args", {})
                raw_cmd = args.get("CommandLine", "") if isinstance(args, dict) else ""
                cmd = str(raw_cmd)
                if cmd.startswith('"') and cmd.endswith('"'):
                    try:
                        decoded = json.loads(cmd)
                        if isinstance(decoded, str):
                            cmd = decoded
                    except json.JSONDecodeError:
                        pass
                result_step = steps[idx + offset] if idx + offset < len(steps) else {}
                exit_code = result_step.get("exit_code")
                if not isinstance(exit_code, int):
                    exit_code = None
                output = str(result_step.get("content", ""))
                events.append(
                    CommandEvent(command=cmd, exit_code=exit_code, output=output)
                )
        idx += 1
    return events


def _regex_flags(check: dict[str, Any]) -> int:
    flags = re.MULTILINE
    if check.get("ignore_case", False):
        flags |= re.IGNORECASE
    if check.get("dotall", False):
        flags |= re.DOTALL
    return flags


def _run_check(
    check: dict[str, Any],
    sandbox: Path,
    response_text: str,
    commands: list[CommandEvent] | None,
) -> CheckResult:
    kind = str(check["type"])
    name = str(check.get("name", kind))

    if kind == "file_exists":
        rel = str(check["path"])
        target = sandbox / rel
        if not target.is_file():
            return CheckResult(name, False, f"missing file: {rel}")
        if check.get("non_empty", True) and target.stat().st_size == 0:
            return CheckResult(name, False, f"empty file: {rel}")
        return CheckResult(name, True, f"exists: {rel}")

    if kind == "no_glob_matches":
        pattern = str(check["pattern"])
        matches = sorted(
            p.relative_to(sandbox).as_posix() for p in sandbox.glob(pattern)
        )
        if matches:
            return CheckResult(
                name, False, f"unexpected files matching {pattern}: {matches}"
            )
        return CheckResult(name, True, f"no files matching {pattern}")

    if kind == "file_regex":
        rel = str(check["path"])
        target = sandbox / rel
        if not target.is_file():
            return CheckResult(name, False, f"missing file: {rel}")
        text = target.read_text(encoding="utf-8", errors="replace")
        if check.get("join_continuations", False):
            text = re.sub(r"\\[ \t]*\r?\n[ \t]*", " ", text)
        pattern = str(check["pattern"])
        matched = re.search(pattern, text, _regex_flags(check)) is not None
        negate = bool(check.get("negate", False))
        ok = (not matched) if negate else matched
        detail = (
            f"{'absent' if negate else 'matched'} /{pattern}/ in {rel}"
            if ok
            else f"{'unexpectedly matched' if negate else 'did not match'} /{pattern}/ in {rel}"
        )
        return CheckResult(name, ok, detail)

    if kind == "response_regex":
        pattern = str(check["pattern"])
        matched = re.search(pattern, response_text, _regex_flags(check)) is not None
        negate = bool(check.get("negate", False))
        ok = (not matched) if negate else matched
        detail = (
            f"{'absent' if negate else 'matched'} /{pattern}/ in response"
            if ok
            else f"{'unexpectedly matched' if negate else 'did not match'} /{pattern}/ in response"
        )
        return CheckResult(name, ok, detail)

    if kind == "command_exit":
        cmd = check["cmd"]
        if isinstance(cmd, list):
            argv = [str(part) for part in cmd]
            shell = False
        else:
            argv = str(cmd)
            shell = True
        expected = int(check.get("expect_exit", 0))
        env = {
            **os.environ,
            "PYTHONPATH": f"{sandbox / 'src'}{os.pathsep}{sandbox}",
        }
        proc = subprocess.run(
            argv,
            cwd=sandbox,
            env=env,
            shell=shell,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=int(check.get("timeout", 30)),
            check=False,
        )
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        ok = proc.returncode == expected
        if ok and "stdout_regex" in check:
            ok = (
                re.search(str(check["stdout_regex"]), proc.stdout, _regex_flags(check))
                is not None
            )
        detail = f"exit={proc.returncode} (expected {expected})"
        if not ok and combined:
            snippet = _sanitize_text(combined[:400], sandbox)
            detail += f": {snippet}"
        return CheckResult(name, ok, detail)

    if kind == "python_check":
        code = str(check["code"])
        env = {
            **os.environ,
            "PYTHONPATH": f"{sandbox / 'src'}{os.pathsep}{sandbox}",
        }
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=sandbox,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=int(check.get("timeout", 30)),
            check=False,
        )
        ok = proc.returncode == 0
        output = (proc.stdout + "\n" + proc.stderr).strip()
        detail = (
            _sanitize_text(output[:200], sandbox) or "ok"
            if ok
            else f"exit={proc.returncode}: {_sanitize_text(output[:400], sandbox)}"
        )
        return CheckResult(name, ok, detail)

    if kind == "transcript_check":
        if commands is None:
            return CheckResult(
                name,
                False,
                "transcript unavailable (missing conversation_id or transcript file)",
            )
        mode = str(check["mode"])
        pattern = str(check["pattern"])
        flags = _regex_flags(check)
        if mode == "forbid_failed_command_regex":
            failed = [
                ev
                for ev in commands
                if re.search(pattern, ev.command, flags)
                and ev.exit_code is not None
                and ev.exit_code != 0
            ]
            if failed:
                sample = _sanitize_text(failed[0].command[:180], sandbox)
                return CheckResult(
                    name,
                    False,
                    f"{len(failed)} failed command(s) matching /{pattern}/ (exit={failed[0].exit_code}: {sample})",
                )
            return CheckResult(name, True, f"0 failed commands matching /{pattern}/")
        if mode == "forbid_command_regex":
            matched_cmds = [
                ev for ev in commands if re.search(pattern, ev.command, flags)
            ]
            if matched_cmds:
                sample = _sanitize_text(matched_cmds[0].command[:180], sandbox)
                return CheckResult(
                    name, False, f"forbidden command matched /{pattern}/: {sample}"
                )
            return CheckResult(name, True, f"no command matched /{pattern}/")
        if mode == "require_command_regex":
            matched_cmds = [
                ev
                for ev in commands
                if re.search(pattern, ev.command, flags)
                and (not check.get("require_zero_exit", False) or ev.exit_code == 0)
            ]
            if matched_cmds:
                return CheckResult(name, True, f"command matched /{pattern}/")
            return CheckResult(name, False, f"no command matched /{pattern}/")
        return CheckResult(name, False, f"unknown transcript_check mode: {mode}")

    return CheckResult(name, False, f"unknown check type: {kind}")


def run_single_case(
    case: dict[str, Any],
    config: EvalConfig,
    model: str,
    keep_tmp: bool,
    source_root: Path,
) -> CaseResult:
    case_id = str(case["id"])
    title = str(case["title"])
    sandbox = Path(tempfile.mkdtemp(prefix=f"wgse-eval-{case_id}-"))
    started = time.monotonic()
    try:
        _stage_sandbox(case, config, source_root, sandbox)
        prompt = _build_prompt(case, config, REPO_ROOT)
        cmd = [
            "agy",
            "-p",
            prompt,
            "--model",
            model,
            "--mode",
            "auto",
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
            "--print-timeout",
            config.print_timeout,
        ]
        proc = subprocess.run(
            cmd,
            cwd=sandbox,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        duration = round(time.monotonic() - started, 2)
        payload = _parse_agy_json(proc.stdout)
        status = str(payload.get("status", "ERROR" if proc.returncode else "UNKNOWN"))
        conversation_id = (
            str(payload["conversation_id"]) if payload.get("conversation_id") else None
        )
        response_text = str(payload.get("response", ""))
        commands = _load_transcript_commands(conversation_id)

        for rel in case.get("grade_copy_from_repo", ()):
            _copy_repo_item(REPO_ROOT, sandbox, str(rel))
        grade_files: dict[str, str] = case.get("grade_fixture_files", {})
        for rel, content in grade_files.items():
            target = sandbox / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_expand_tokens(content), encoding="utf-8", newline="\n")

        check_results = [
            _run_check(chk, sandbox, response_text, commands)
            for chk in case.get("checks", ())
        ]
        all_passed = proc.returncode == 0 and all(c.passed for c in check_results)
        error: str | None = None
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout).strip()[:300]
            error = _sanitize_text(err_msg, sandbox) or f"agy exited {proc.returncode}"
        return CaseResult(
            case_id=case_id,
            title=title,
            passed=all_passed,
            duration_seconds=duration,
            agy_status=status,
            agy_returncode=proc.returncode,
            conversation_id=conversation_id,
            checks=check_results,
            error=error,
        )
    except Exception as exc:
        duration = round(time.monotonic() - started, 2)
        return CaseResult(
            case_id=case_id,
            title=title,
            passed=False,
            duration_seconds=duration,
            agy_status="EXCEPTION",
            agy_returncode=-1,
            conversation_id=None,
            error=_sanitize_text(f"{type(exc).__name__}: {exc}", sandbox),
        )
    finally:
        if keep_tmp:
            print(f"[keep-tmp] {case_id}: {sandbox}", file=sys.stderr)
        else:
            shutil.rmtree(sandbox, ignore_errors=True)


def _git_short_head() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _print_scoreboard(
    tag: str, model: str, results: list[CaseResult]
) -> tuple[int, int, float]:
    passed = sum(1 for r in results if r.passed)
    total = len(results)
    pct = round((passed / total) * 100.0, 1) if total else 0.0
    print(f"\n=== Eval Scoreboard [{tag}] ({model}) ===")
    print(f"{'CASE':<40} {'RESULT':<8} {'TIME':>7}  SUMMARY")
    print("-" * 92)
    for res in results:
        status = "PASS" if res.passed else "FAIL"
        failed_checks = [c for c in res.checks if not c.passed]
        if res.passed:
            summary = f"{len(res.checks)}/{len(res.checks)} checks passed"
        elif res.error and not failed_checks:
            summary = res.error[:60]
        else:
            first = failed_checks[0] if failed_checks else None
            summary = (
                f"{len(res.checks) - len(failed_checks)}/{len(res.checks)} — "
                f"{first.name}: {first.detail}"
                if first
                else "failed"
            )
            summary = summary[:80]
        print(f"{res.case_id:<40} {status:<8} {res.duration_seconds:>6.1f}s  {summary}")
    print("-" * 92)
    print(f"TOTAL: {passed}/{total} passed ({pct:.1f}%)\n")
    return passed, total, pct


def _compare_results(results_dir: Path, tag_a: str, tag_b: str) -> int:
    path_a = results_dir / f"{tag_a}.json"
    path_b = results_dir / f"{tag_b}.json"
    for p in (path_a, path_b):
        if not p.is_file():
            print(f"Missing result file: {p}", file=sys.stderr)
            return 2
    data_a: dict[str, Any] = json.loads(path_a.read_text(encoding="utf-8"))
    data_b: dict[str, Any] = json.loads(path_b.read_text(encoding="utf-8"))
    map_a = {c["id"]: c for c in data_a.get("cases", [])}
    map_b = {c["id"]: c for c in data_b.get("cases", [])}
    all_ids = list(dict.fromkeys([*map_a.keys(), *map_b.keys()]))
    print(f"\n=== Compare: {tag_a} -> {tag_b} ===")
    print(f"{'CASE':<40} {tag_a:<10} {tag_b:<10} DELTA")
    print("-" * 76)
    for cid in all_ids:
        pa = bool(map_a[cid]["passed"]) if cid in map_a else None
        pb = bool(map_b[cid]["passed"]) if cid in map_b else None
        sa = "PASS" if pa else ("FAIL" if pa is False else "-")
        sb = "PASS" if pb else ("FAIL" if pb is False else "-")
        delta = (
            "IMPROVED"
            if pa is False and pb is True
            else ("REGRESSED" if pa is True and pb is False else "same")
        )
        print(f"{cid:<40} {sa:<10} {sb:<10} {delta}")
    sa_tot = data_a.get("summary", {})
    sb_tot = data_b.get("summary", {})
    print("-" * 76)
    print(
        f"{tag_a}: {sa_tot.get('passed', 0)}/{sa_tot.get('total', 0)} ({sa_tot.get('pct', 0.0)}%)  ->  "
        f"{tag_b}: {sb_tot.get('passed', 0)}/{sb_tot.get('total', 0)} ({sb_tot.get('pct', 0.0)}%)\n"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--tag", default="run", help="Name for results/<tag>.json")
    parser.add_argument("--model", help="Override agy model from config.json")
    parser.add_argument(
        "--print-timeout",
        help="Override agy --print-timeout from config.json (e.g. 210s)",
    )
    parser.add_argument("--workers", type=int, help="Override parallel worker count")
    parser.add_argument(
        "--case",
        action="append",
        dest="selected_cases",
        help="Run only specified case id(s); repeatable",
    )
    parser.add_argument(
        "--keep-tmp",
        action="store_true",
        help="Keep temporary case sandboxes for debugging",
    )
    parser.add_argument(
        "--repo-ref",
        help="Optional git ref (e.g. HEAD or origin/main) to source AGENTS.md, skills, and repo files from",
    )
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("TAG_A", "TAG_B"),
        help="Compare two saved result tags and exit",
    )
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.print_timeout:
        config = replace(config, print_timeout=args.print_timeout)
    results_dir = REPO_ROOT / config.results_dir

    if args.compare:
        return _compare_results(results_dir, args.compare[0], args.compare[1])

    model = args.model or config.model
    workers = args.workers or config.workers
    cases = load_cases(args.cases)
    if args.selected_cases:
        wanted = set(args.selected_cases)
        cases = [c for c in cases if str(c["id"]) in wanted]
        if not cases:
            print(f"No cases matched: {sorted(wanted)}", file=sys.stderr)
            return 2

    ref_tmp_dir: Path | None = None
    source_root = REPO_ROOT
    source_ref = "worktree"
    source_commit = "worktree"
    if args.repo_ref:
        rev_chk = subprocess.run(
            ["git", "rev-parse", "--verify", "--short", f"{args.repo_ref}^{{commit}}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if rev_chk.returncode != 0:
            err = rev_chk.stderr.strip() or f"invalid --repo-ref: {args.repo_ref}"
            print(err, file=sys.stderr)
            return 2
        source_ref = args.repo_ref
        source_commit = rev_chk.stdout.strip()
        ref_tmp_dir = Path(tempfile.mkdtemp(prefix="wgse-eval-ref-"))
        paths_to_export: list[str] = [
            config.agents_md,
            *config.extra_instruction_files,
            *config.skills_dirs,
            *config.shared_repo_files,
        ]
        for case in cases:
            paths_to_export.extend(str(p) for p in case.get("copy_from_repo", ()))
        # Keep only paths that exist in the target git ref.
        existing: list[str] = []
        for rel in dict.fromkeys(paths_to_export):
            chk = subprocess.run(
                ["git", "cat-file", "-e", f"{args.repo_ref}:{rel}"],
                cwd=REPO_ROOT,
                capture_output=True,
                check=False,
            )
            if chk.returncode == 0:
                existing.append(rel)
        if existing:
            archive = subprocess.run(
                ["git", "archive", args.repo_ref, "--", *existing],
                cwd=REPO_ROOT,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ["tar", "-xf", "-", "-C", str(ref_tmp_dir)],
                input=archive.stdout,
                check=True,
            )
        source_root = ref_tmp_dir

    print(
        f"Running {len(cases)} eval case(s) with model={model}, workers={workers}, "
        f"tag={args.tag}, source={args.repo_ref or 'worktree'}..."
    )
    results_by_id: dict[str, CaseResult] = {}
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    run_single_case, case, config, model, args.keep_tmp, source_root
                ): str(case["id"])
                for case in cases
            }
            for future in concurrent.futures.as_completed(future_map):
                cid = future_map[future]
                res = future.result()
                results_by_id[cid] = res
                mark = "PASS" if res.passed else "FAIL"
                print(f"  [{mark}] {cid} ({res.duration_seconds:.1f}s)", flush=True)
    finally:
        if ref_tmp_dir is not None:
            shutil.rmtree(ref_tmp_dir, ignore_errors=True)

    ordered = [results_by_id[str(c["id"])] for c in cases]
    passed, total, pct = _print_scoreboard(args.tag, model, ordered)

    results_dir.mkdir(parents=True, exist_ok=True)
    out_path = results_dir / f"{args.tag}.json"
    report = {
        "tag": args.tag,
        "model": model,
        "runner_commit": _git_short_head(),
        "source_ref": source_ref,
        "source_commit": source_commit,
        "summary": {"passed": passed, "total": total, "pct": pct},
        "cases": [
            {
                "id": r.case_id,
                "title": r.title,
                "passed": r.passed,
                "duration_seconds": r.duration_seconds,
                "agy_status": r.agy_status,
                "agy_returncode": r.agy_returncode,
                "error": r.error,
                "checks": [
                    {"name": c.name, "passed": c.passed, "detail": c.detail}
                    for c in r.checks
                ],
            }
            for r in ordered
        ],
    }
    out_path.write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"Saved results to {out_path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
