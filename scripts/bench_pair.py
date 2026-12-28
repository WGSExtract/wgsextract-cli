#!/usr/bin/env python3
"""Local paired ABBA benchmark helper for side-by-side timing comparisons.

Strictly for local/on-demand developer and perf-worker runs — never collected
by pytest or wired into PR CI workflows.

Executes alternating A, B, B, A rounds in the same time window so linear host
load drift cancels across paired observations. Supports comparing two commands,
two existing worktrees, or two git refs (checked out in temporary detached
worktrees), optionally wrapping each timed invocation in ``agent-coord run``.

Usage:
  python scripts/bench_pair.py \\
    --cmd-a "python -c 'sum(range(50000))'" \\
    --cmd-b "python -c 'sum(range(50000))'" \\
    --rounds 2

  agent-coord run --exclusive-lock bench --headroom 2 --label bench-pair \\
    --cores 2 --mem 2G -- python scripts/bench_pair.py \\
      --ref-a main --ref-b HEAD \\
      --cmd "pixi run -e dev pytest -q tests/test_ci_changes.py" --rounds 2

Size the outer lease from a trial run. Use either an outer lease for the whole
comparison or --lease for separate leases, not both. See the timing lease guide
in docs/developer_setup.md.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

import psutil

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.safe_kill import safe_killpg  # noqa: E402

Side = Literal["A", "B"]

_TERM_GRACE_SECONDS = 2.0
_KILL_GRACE_SECONDS = 5.0
_MAX_POSIX_PID = 0x7FFFFFFF

# Executed inside `agent-coord run -- ...` so lease queue wait time is excluded
# from the reported wall-clock duration.
_LEASE_TIMER_SNIPPET = (
    "import pathlib, subprocess, sys, time; "
    "out = pathlib.Path(sys.argv[1]); "
    "cmd = sys.argv[2]; "
    "t0 = time.perf_counter(); "
    "proc = subprocess.run(cmd, shell=True); "
    "elapsed = time.perf_counter() - t0; "
    "out.write_text(f'{elapsed:.9f}\\n', encoding='utf-8'); "
    "raise SystemExit(proc.returncode)"
)


@dataclass(frozen=True)
class RunRecord:
    order: int
    round_index: int
    pair_index: int
    side: Side
    label: str
    elapsed_seconds: float


@dataclass(frozen=True)
class PairRecord:
    pair_index: int
    round_index: int
    order_pattern: str
    a_seconds: float
    b_seconds: float
    ratio_b_over_a: float
    speedup_pct: float


@dataclass(frozen=True)
class BenchSummary:
    label_a: str
    label_b: str
    cmd_a: str
    cmd_b: str
    rounds: int
    warmup: int
    leased: bool
    runs: list[RunRecord]
    pairs: list[PairRecord]
    median_a: float
    min_a: float
    max_a: float
    median_b: float
    min_b: float
    max_b: float
    median_ratio: float
    min_ratio: float
    max_ratio: float
    speedup_from_medians_pct: float
    median_paired_speedup_pct: float


def _git_repo_root(cwd: Path) -> Path:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Not inside a git repository ({cwd}): {proc.stderr.strip()}"
        )
    return Path(proc.stdout.strip())


@contextmanager
def _detached_worktree(
    repo_root: Path,
    ref: str,
    base_tmp: Path,
    tag: str,
    cleanup_errors: list[str] | None = None,
) -> Iterator[Path]:
    wt_dir = base_tmp / f"wt-{tag}"
    add = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(wt_dir), ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if add.returncode != 0:
        raise RuntimeError(
            f"Failed to create detached worktree for ref {ref!r}: {add.stderr.strip()}"
        )
    try:
        yield wt_dir
    finally:
        active_error = sys.exc_info()[0] is not None
        remove = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

        if remove.returncode != 0:
            message = (
                f"Failed to remove detached worktree {wt_dir}: {remove.stderr.strip()}"
            )
            if cleanup_errors is not None:
                cleanup_errors.append(message)
            elif active_error:
                print(message, file=sys.stderr)
            else:
                raise RuntimeError(message)


def _parse_env(entries: list[str]) -> dict[str, str]:
    env = dict(os.environ)
    for item in entries:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"Invalid --env entry {item!r}; expected KEY=VALUE")
        env[key] = value
    return env


def _posix_group_descendants(pgid: int) -> dict[int, psutil.Process]:
    """Snapshot identity-bound non-leader processes in POSIX process group ``pgid``."""
    descendants: dict[int, psutil.Process] = {}
    if sys.platform != "win32":
        for pid in psutil.pids():
            if type(pid) is not int or not (1 < pid <= _MAX_POSIX_PID) or pid == pgid:
                continue
            try:
                candidate = psutil.Process(pid)
                # Bind process identity (create_time) before reading pgid, then
                # re-verify the same process instance is still running so a PID
                # reused around getpgid() is never captured.
                candidate.create_time()
                if os.getpgid(pid) != pgid:
                    continue
                if not candidate.is_running():
                    continue
                descendants[pid] = candidate
            except (OSError, psutil.Error):
                continue
    return descendants


def _descendant_is_alive(descendant: psutil.Process) -> bool:
    """Return True while ``descendant`` is running (absent or zombie is dead)."""
    try:
        return bool(
            descendant.is_running() and descendant.status() != psutil.STATUS_ZOMBIE
        )
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _terminate_process_tree(
    proc: subprocess.Popen[str], *, grace_seconds: float | None = None
) -> None:
    """Terminate and reap ``proc`` and every descendant in its process tree."""
    grace = _TERM_GRACE_SECONDS if grace_seconds is None else grace_seconds
    kill_deadline: float | None = None
    survivors: list[int] = []
    try:
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            pgid = proc.pid
            if type(pgid) is not int or not (1 < pgid <= _MAX_POSIX_PID):
                raise ValueError(
                    f"Refusing to signal invalid POSIX process group id: {pgid!r}"
                )
            # Capture group members before signalling: on macOS, killpg(pgid, 0)
            # can return EPERM or stop reporting an orphaned group before a
            # dying descendant transitions to zombie or disappears.
            descendants = _posix_group_descendants(pgid)
            try:
                safe_killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + grace
            try:
                while time.monotonic() < deadline:
                    descendants = {
                        pid: child
                        for pid, child in descendants.items()
                        if _descendant_is_alive(child)
                    }
                    if proc.poll() is not None and not descendants:
                        try:
                            safe_killpg(pgid, 0)
                        except ProcessLookupError:
                            break
                        except PermissionError:
                            pass
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.025, remaining))
            finally:
                descendants = {
                    pid: child
                    for pid, child in descendants.items()
                    if _descendant_is_alive(child)
                }
                for pid, child in _posix_group_descendants(pgid).items():
                    descendants.setdefault(pid, child)
                needs_kill = proc.poll() is None or bool(descendants)
                if not needs_kill:
                    try:
                        safe_killpg(pgid, 0)
                        needs_kill = True
                    except ProcessLookupError:
                        needs_kill = False
                    except PermissionError:
                        needs_kill = True
                if needs_kill:
                    try:
                        safe_killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    # Also signal every surviving identity-bound descendant handle
                    # directly so descendants that left the process group during
                    # TERM grace (or when killpg fails) cannot survive.
                    for child in descendants.values():
                        if _descendant_is_alive(child):
                            try:
                                child.kill()
                            except psutil.Error:
                                pass
                    kill_deadline = time.monotonic() + _KILL_GRACE_SECONDS
                    # Reap the group leader first so a zombie leader owned by
                    # this process does not keep killpg(pgid, 0) succeeding.
                    if proc.poll() is None:
                        try:
                            proc.wait(
                                timeout=max(0.0, kill_deadline - time.monotonic())
                            )
                        except subprocess.TimeoutExpired:
                            pass
                    while time.monotonic() < kill_deadline:
                        proc.poll()
                        descendants = {
                            pid: child
                            for pid, child in descendants.items()
                            if _descendant_is_alive(child)
                        }
                        if not descendants and proc.returncode is not None:
                            try:
                                safe_killpg(pgid, 0)
                            except (ProcessLookupError, PermissionError):
                                break
                        remaining = kill_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(0.01, remaining))
                    proc.poll()
                    descendants = {
                        pid: child
                        for pid, child in descendants.items()
                        if _descendant_is_alive(child)
                    }
                    if descendants:
                        survivors.extend(sorted(descendants))
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            deadline_end = (
                kill_deadline
                if kill_deadline is not None
                else time.monotonic() + _KILL_GRACE_SECONDS
            )
            remaining = max(0.0, deadline_end - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.poll()
        if proc.poll() is None and proc.pid not in survivors:
            survivors.insert(0, proc.pid)
        if survivors:
            print(
                f"Warning: process tree teardown timed out after "
                f"{_KILL_GRACE_SECONDS:.1f}s; surviving PID(s): "
                f"{', '.join(str(pid) for pid in survivors)}",
                file=sys.stderr,
            )


def _run_managed(
    cmd: str | list[str],
    *,
    shell: bool,
    cwd: Path,
    env: dict[str, str],
    timeout: float | None,
    verbose: bool,
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` in its own process group and kill+reap the tree on abort."""
    stdout_target = None if verbose else subprocess.PIPE
    stderr_target = None if verbose else subprocess.PIPE
    if sys.platform == "win32":
        proc = subprocess.Popen(
            cmd,
            shell=shell,
            cwd=cwd,
            env=env,
            stdout=stdout_target,
            stderr=stderr_target,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        proc = subprocess.Popen(
            cmd,
            shell=shell,
            cwd=cwd,
            env=env,
            stdout=stdout_target,
            stderr=stderr_target,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        # Terminate and reap the entire process tree on TimeoutExpired,
        # KeyboardInterrupt, or any other abort before re-raising.
        _terminate_process_tree(proc)
        raise
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _measure_once(
    cmd: str,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float | None,
    lease: bool,
    lease_cores: str,
    lease_mem: str,
    lease_label: str,
    lease_args: list[str],
    timing_dir: Path,
    verbose: bool,
) -> float:
    if lease:
        timing_file = timing_dir / f"timing-{time.time_ns()}.txt"
        argv = [
            "agent-coord",
            "run",
            "--cores",
            lease_cores,
            "--mem",
            lease_mem,
            "--label",
            lease_label,
            *lease_args,
            "--",
            sys.executable,
            "-c",
            _LEASE_TIMER_SNIPPET,
            str(timing_file),
            cmd,
        ]
        proc = _run_managed(
            argv,
            shell=False,
            cwd=cwd,
            env=env,
            timeout=timeout,
            verbose=verbose,
        )
        if proc.returncode != 0:
            detail = ""
            if not verbose:
                tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
                detail = f"\n{tail[-1000:]}" if tail else ""
            raise RuntimeError(
                f"Command failed under agent-coord (exit {proc.returncode}): {cmd}{detail}"
            )
        if not timing_file.is_file():
            raise RuntimeError(
                f"Missing timing measurement file after leased run: {timing_file}"
            )
        return float(timing_file.read_text(encoding="utf-8").strip())

    started = time.perf_counter()
    proc = _run_managed(
        cmd,
        shell=True,
        cwd=cwd,
        env=env,
        timeout=timeout,
        verbose=verbose,
    )
    elapsed = time.perf_counter() - started
    if proc.returncode != 0:
        detail = ""
        if not verbose:
            tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
            detail = f"\n{tail[-1000:]}" if tail else ""
        raise RuntimeError(f"Command failed (exit {proc.returncode}): {cmd}{detail}")
    return elapsed


def _speedup_pct(a_seconds: float, b_seconds: float) -> float:
    if a_seconds <= 0:
        return 0.0
    return ((a_seconds - b_seconds) / a_seconds) * 100.0


def run_abba(
    *,
    cmd_a: str,
    cmd_b: str,
    cwd_a: Path,
    cwd_b: Path,
    label_a: str,
    label_b: str,
    rounds: int,
    warmup: int,
    env: dict[str, str],
    timeout: float | None,
    lease: bool,
    lease_cores: str,
    lease_mem: str,
    lease_label: str,
    lease_args: list[str],
    verbose: bool,
) -> BenchSummary:
    if lease and shutil.which("agent-coord") is None:
        raise RuntimeError(
            "--lease requested, but 'agent-coord' was not found on PATH."
        )

    runs: list[RunRecord] = []
    pairs: list[PairRecord] = []

    with tempfile.TemporaryDirectory(
        prefix="wgse-bench-pair-timing-", ignore_cleanup_errors=True
    ) as tmp:
        timing_dir = Path(tmp)

        for warm_idx in range(1, warmup + 1):
            for side, cmd, cwd in (("A", cmd_a, cwd_a), ("B", cmd_b, cwd_b)):
                _measure_once(
                    cmd,
                    cwd=cwd,
                    env=env,
                    timeout=timeout,
                    lease=lease,
                    lease_cores=lease_cores,
                    lease_mem=lease_mem,
                    lease_label=f"{lease_label}-warmup{warm_idx}-{side}",
                    lease_args=lease_args,
                    timing_dir=timing_dir,
                    verbose=verbose,
                )

        order = 0
        pair_index = 0
        for round_index in range(1, rounds + 1):
            half_patterns: tuple[tuple[Side, Side], ...] = (("A", "B"), ("B", "A"))
            for pattern in half_patterns:
                pair_index += 1
                pair_times: dict[Side, float] = {}
                for side in pattern:
                    order += 1
                    cmd = cmd_a if side == "A" else cmd_b
                    cwd = cwd_a if side == "A" else cwd_b
                    label = label_a if side == "A" else label_b
                    elapsed = _measure_once(
                        cmd,
                        cwd=cwd,
                        env=env,
                        timeout=timeout,
                        lease=lease,
                        lease_cores=lease_cores,
                        lease_mem=lease_mem,
                        lease_label=f"{lease_label}-r{round_index}-p{pair_index}-{side}",
                        lease_args=lease_args,
                        timing_dir=timing_dir,
                        verbose=verbose,
                    )
                    pair_times[side] = elapsed
                    runs.append(
                        RunRecord(
                            order=order,
                            round_index=round_index,
                            pair_index=pair_index,
                            side=side,
                            label=label,
                            elapsed_seconds=elapsed,
                        )
                    )
                a_t = pair_times["A"]
                b_t = pair_times["B"]
                ratio = (b_t / a_t) if a_t > 0 else 0.0
                pairs.append(
                    PairRecord(
                        pair_index=pair_index,
                        round_index=round_index,
                        order_pattern="".join(pattern),
                        a_seconds=a_t,
                        b_seconds=b_t,
                        ratio_b_over_a=ratio,
                        speedup_pct=_speedup_pct(a_t, b_t),
                    )
                )

    a_values = [p.a_seconds for p in pairs]
    b_values = [p.b_seconds for p in pairs]
    ratios = [p.ratio_b_over_a for p in pairs]
    paired_speedups = [p.speedup_pct for p in pairs]

    median_a = statistics.median(a_values)
    median_b = statistics.median(b_values)

    return BenchSummary(
        label_a=label_a,
        label_b=label_b,
        cmd_a=cmd_a,
        cmd_b=cmd_b,
        rounds=rounds,
        warmup=warmup,
        leased=lease,
        runs=runs,
        pairs=pairs,
        median_a=median_a,
        min_a=min(a_values),
        max_a=max(a_values),
        median_b=median_b,
        min_b=min(b_values),
        max_b=max(b_values),
        median_ratio=statistics.median(ratios),
        min_ratio=min(ratios),
        max_ratio=max(ratios),
        speedup_from_medians_pct=_speedup_pct(median_a, median_b),
        median_paired_speedup_pct=statistics.median(paired_speedups),
    )


def format_markdown(summary: BenchSummary) -> str:
    lines: list[str] = [
        f"### Paired ABBA benchmark: `{summary.label_a}` vs `{summary.label_b}`",
        "",
        f"- Rounds: {summary.rounds} ({len(summary.runs)} runs, {len(summary.pairs)} pairs; pattern `ABBA`)",
        f"- Warmup pairs: {summary.warmup}",
        f"- `agent-coord` lease: {'yes' if summary.leased else 'no'}",
        f"- A (`{summary.label_a}`): `{summary.cmd_a}`",
        f"- B (`{summary.label_b}`): `{summary.cmd_b}`",
        "",
        "#### Per-run timings",
        "",
        "| Run | Round | Pair | Side | Label | Elapsed (s) |",
        "| ---: | ---: | ---: | :---: | :--- | ---: |",
    ]
    for run in summary.runs:
        lines.append(
            f"| {run.order} | {run.round_index} | {run.pair_index} | "
            f"{run.side} | {run.label} | {run.elapsed_seconds:.4f} |"
        )

    lines.extend(
        [
            "",
            "#### Paired observations",
            "",
            f"| Pair | Round | Order | {summary.label_a} (s) | {summary.label_b} (s) | Ratio (B/A) | Speedup (%) |",
            "| ---: | ---: | :---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for pair in summary.pairs:
        lines.append(
            f"| {pair.pair_index} | {pair.round_index} | {pair.order_pattern} | "
            f"{pair.a_seconds:.4f} | {pair.b_seconds:.4f} | "
            f"{pair.ratio_b_over_a:.4f} | {pair.speedup_pct:+.2f}% |"
        )

    lines.extend(
        [
            "",
            "#### Summary",
            "",
            f"| Stat | {summary.label_a} (s) | {summary.label_b} (s) | Ratio (B/A) | Speedup (B vs A) |",
            "| :--- | ---: | ---: | ---: | ---: |",
            (
                f"| Median | {summary.median_a:.4f} | {summary.median_b:.4f} | "
                f"{summary.median_ratio:.4f} | {summary.speedup_from_medians_pct:+.2f}% "
                f"(paired median {summary.median_paired_speedup_pct:+.2f}%) |"
            ),
            (
                f"| Min | {summary.min_a:.4f} | {summary.min_b:.4f} | "
                f"{summary.min_ratio:.4f} | |"
            ),
            (
                f"| Max | {summary.max_a:.4f} | {summary.max_b:.4f} | "
                f"{summary.max_ratio:.4f} | |"
            ),
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run paired ABBA side-by-side timings between two commands, "
            "worktrees, or git refs (local/on-demand only)."
        )
    )
    parser.add_argument(
        "--cmd",
        type=str,
        default=None,
        help="Shared command for both A and B (used with --ref-a/--ref-b or --worktree-a/--worktree-b).",
    )
    parser.add_argument(
        "--cmd-a", type=str, default=None, help="Command for baseline A."
    )
    parser.add_argument(
        "--cmd-b", type=str, default=None, help="Command for candidate B."
    )
    parser.add_argument(
        "--ref-a",
        type=str,
        default=None,
        help="Git ref for baseline A (checked out in a temporary detached worktree).",
    )
    parser.add_argument(
        "--ref-b",
        type=str,
        default=None,
        help="Git ref for candidate B (checked out in a temporary detached worktree).",
    )
    parser.add_argument(
        "--worktree-a",
        type=Path,
        default=None,
        help="Working directory / worktree for baseline A.",
    )
    parser.add_argument(
        "--worktree-b",
        type=Path,
        default=None,
        help="Working directory / worktree for candidate B.",
    )
    parser.add_argument(
        "--label-a", type=str, default=None, help="Display label for A."
    )
    parser.add_argument(
        "--label-b", type=str, default=None, help="Display label for B."
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=2,
        help="Number of ABBA rounds (default: 2 -> 4 runs each / 4 pairs).",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=0,
        help="Untimed A/B warmup pairs before ABBA rounds (default: 0).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Optional per-run timeout in seconds.",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra environment variable for both commands (repeatable).",
    )
    parser.add_argument(
        "--lease",
        action="store_true",
        help="Use a separate `agent-coord run` lease for each invocation.",
    )
    parser.add_argument(
        "--lease-cores",
        type=str,
        default="1",
        help="Cores argument passed to `agent-coord run --cores` (default: 1).",
    )
    parser.add_argument(
        "--lease-mem",
        type=str,
        default="2G",
        help="Memory argument passed to `agent-coord run --mem` (default: 2G).",
    )
    parser.add_argument(
        "--lease-label",
        type=str,
        default="bench-pair",
        help="Label prefix passed to `agent-coord run --label` (default: bench-pair).",
    )
    parser.add_argument(
        "--lease-arg",
        action="append",
        default=[],
        help="Additional argument forwarded to `agent-coord run` (repeatable).",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        help="Optional path to write structured JSON results (e.g. out/bench_pair.json).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Stream command stdout/stderr instead of capturing it.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.rounds < 1:
        print("--rounds must be >= 1", file=sys.stderr)
        return 2
    if args.warmup < 0:
        print("--warmup must be >= 0", file=sys.stderr)
        return 2
    if (args.ref_a is None) != (args.ref_b is None):
        print("Pass both --ref-a and --ref-b together.", file=sys.stderr)
        return 2
    if args.ref_a is not None and (
        args.worktree_a is not None or args.worktree_b is not None
    ):
        print(
            "Cannot combine --ref-a/--ref-b with --worktree-a/--worktree-b.",
            file=sys.stderr,
        )
        return 2

    cmd_a = args.cmd_a or args.cmd
    cmd_b = args.cmd_b or args.cmd
    if not cmd_a or not cmd_b:
        print(
            "Provide --cmd-a and --cmd-b (or --cmd with --ref-a/--ref-b or --worktree-a/--worktree-b).",
            file=sys.stderr,
        )
        return 2

    try:
        env = _parse_env(args.env)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    label_a = (
        args.label_a
        or args.ref_a
        or (args.worktree_a.name if args.worktree_a is not None else "A")
    )
    label_b = (
        args.label_b
        or args.ref_b
        or (args.worktree_b.name if args.worktree_b is not None else "B")
    )

    cleanup_errors: list[str] = []
    try:
        if args.ref_a is not None and args.ref_b is not None:
            repo_root = _git_repo_root(Path.cwd())
            with (
                tempfile.TemporaryDirectory(
                    prefix="wgse-bench-pair-wt-", ignore_cleanup_errors=True
                ) as wt_base,
                _detached_worktree(
                    repo_root, args.ref_a, Path(wt_base), "a", cleanup_errors
                ) as cwd_a,
                _detached_worktree(
                    repo_root, args.ref_b, Path(wt_base), "b", cleanup_errors
                ) as cwd_b,
            ):
                summary = run_abba(
                    cmd_a=cmd_a,
                    cmd_b=cmd_b,
                    cwd_a=cwd_a,
                    cwd_b=cwd_b,
                    label_a=label_a,
                    label_b=label_b,
                    rounds=args.rounds,
                    warmup=args.warmup,
                    env=env,
                    timeout=args.timeout,
                    lease=args.lease,
                    lease_cores=args.lease_cores,
                    lease_mem=args.lease_mem,
                    lease_label=args.lease_label,
                    lease_args=args.lease_arg,
                    verbose=args.verbose,
                )
        else:
            cwd_a = (args.worktree_a or Path.cwd()).resolve()
            cwd_b = (args.worktree_b or Path.cwd()).resolve()
            if not cwd_a.is_dir():
                raise RuntimeError(f"Worktree A directory does not exist: {cwd_a}")
            if not cwd_b.is_dir():
                raise RuntimeError(f"Worktree B directory does not exist: {cwd_b}")
            summary = run_abba(
                cmd_a=cmd_a,
                cmd_b=cmd_b,
                cwd_a=cwd_a,
                cwd_b=cwd_b,
                label_a=label_a,
                label_b=label_b,
                rounds=args.rounds,
                warmup=args.warmup,
                env=env,
                timeout=args.timeout,
                lease=args.lease,
                lease_cores=args.lease_cores,
                lease_mem=args.lease_mem,
                lease_label=args.lease_label,
                lease_args=args.lease_arg,
                verbose=args.verbose,
            )
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        for message in cleanup_errors:
            print(message, file=sys.stderr)
        print(f"Benchmark error: {exc}", file=sys.stderr)
        return 1

    for message in cleanup_errors:
        print(message, file=sys.stderr)
    print(format_markdown(summary))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(asdict(summary), indent=2) + "\n", encoding="utf-8"
        )
    return int(bool(cleanup_errors))


if __name__ == "__main__":
    raise SystemExit(main())
