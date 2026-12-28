"""Keep whole-machine leases out of tracked scripts and runbooks by default."""

import subprocess
from pathlib import Path

REPOSITORY_GUARD = True

ROOT = Path(__file__).resolve().parents[1]

# Exact (path, stripped source line) exceptions must explain why a named lock
# is insufficient, for example for final whole-system energy measurements.
_WHOLE_MACHINE_REASONS: dict[tuple[str, str], str] = {}


def test_whole_machine_leases_have_a_reason() -> None:
    result = subprocess.run(
        [
            "git",
            "grep",
            "--line-number",
            "--null",
            "--no-color",
            "-I",
            "-E",
            "-e",
            r"(^|[^[:alnum:]_-])--exclusive([^[:alnum:]_-]|$)",
            "--",
            ".agents",
            ".github",
            "docs",
            "scripts",
            "native/bench",
            "justfile",
            "pixi.toml",
            ":(glob)**/*.md",
            ":(glob)**/*.sh",
            ":(glob)**/*.ps1",
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=15,
    )
    if result.returncode == 1:  # No matches.
        return
    result.check_returncode()

    violations = []
    for match in result.stdout.decode("utf-8", errors="replace").splitlines():
        path, number, line = match.split("\0", 2)
        if not _WHOLE_MACHINE_REASONS.get((path, line.strip()), "").strip():
            violations.append(f"{path}:{number}: {line.strip()}")
    assert not violations, (
        "Use --exclusive-lock bench --headroom N for timing runs, or document "
        "why whole-machine isolation is needed in _WHOLE_MACHINE_REASONS:\n"
        + "\n".join(violations)
    )
