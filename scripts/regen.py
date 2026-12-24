"""Regenerate tracked outputs and warm CLI help; --resolve stages merge resolutions."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_GENERATOR_COMMANDS = (
    ("scripts/gen_output_schemas.py",),
    ("scripts/gen_report_schema.py",),
    ("scripts/gen_server_contracts.py",),
    ("scripts/gen_go_responses.py",),
)
OPENAPI_COMMAND = ("scripts/gen_server_openapi.py", "--gui")
GENERATOR_COMMANDS = (*CONTRACT_GENERATOR_COMMANDS, OPENAPI_COMMAND)
GENERATED = (
    "src/wgsextract_cli/assets/schemas/wgsextract.sample.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.steps.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.result.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.roh.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.recheck.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.delta.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.methylation-regions-hp.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.paraphase.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.panel.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.report.1.schema.json",
    "src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json",
    "daemon/internal/jobs/responses_generated.go",
    "daemon/internal/library/responses_generated.go",
    "daemon/internal/server/responses_generated.go",
    "gui/app/shared/generated/result-records.ts",
    "gui/app/shared/generated/report-records.ts",
)
RETIRED_GENERATED = (
    "docs/api.md",
    "docs/commands.md",
    "docs/configuration.md",
    "src/wgsextract_cli/assets/cli/help-index.json",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resolve", action="store_true")
    mode.add_argument(
        "--check", action="store_true", help="Check tracked contracts without writing"
    )
    args = parser.parse_args()
    retired: list[str] = []
    if args.resolve:
        unresolved = subprocess.check_output(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
        ).splitlines()
        retired = sorted(set(unresolved).intersection(RETIRED_GENERATED))
        sources = {
            path for path in unresolved if path not in GENERATED and path not in retired
        }
        if sources:
            parser.error(
                "resolve and stage source conflicts first: "
                + ", ".join(sorted(sources))
            )
    if args.check:
        for check_command in CONTRACT_GENERATOR_COMMANDS:
            result = subprocess.run(
                [sys.executable, *check_command, "--check"], cwd=ROOT, check=False
            )
            if result.returncode:
                raise SystemExit(result.returncode)
        return
    for command in GENERATOR_COMMANDS:
        subprocess.run([sys.executable, *command], cwd=ROOT, check=True)
    subprocess.run(
        [sys.executable, "-m", "wgsextract_cli.cli.help_index"], cwd=ROOT, check=True
    )
    if args.resolve:
        for path in retired:
            (ROOT / path).unlink(missing_ok=True)
        subprocess.run(
            [
                "git",
                "add",
                "--",
                *GENERATED,
                *retired,
            ],
            cwd=ROOT,
            check=True,
        )


if __name__ == "__main__":
    main()
