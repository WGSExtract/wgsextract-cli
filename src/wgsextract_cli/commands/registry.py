from __future__ import annotations

import argparse
from dataclasses import dataclass
from importlib import import_module
from types import ModuleType

from ._registry_metadata import (
    ADVANCED as ADVANCED,
)
from ._registry_metadata import (
    ADVANCED_SUBCOMMANDS as ADVANCED_SUBCOMMANDS,
)
from ._registry_metadata import (
    COMMAND_TIERS as COMMAND_TIERS,
)
from ._registry_metadata import (
    CORE as CORE,
)
from ._registry_metadata import (
    DEPRECATED as DEPRECATED,
)
from ._registry_metadata import (
    DEPRECATIONS as DEPRECATIONS,
)
from ._registry_metadata import (
    JOURNEYS as JOURNEYS,
)
from ._registry_metadata import (
    SETUP as SETUP,
)
from ._registry_metadata import (
    TIERS as TIERS,
)
from ._registry_metadata import (
    CommandTier as CommandTier,
)
from ._registry_metadata import (
    Deprecation as Deprecation,
)
from ._registry_metadata import (
    Journey as Journey,
)
from ._registry_metadata import (
    command_tier as command_tier,
)


@dataclass(frozen=True)
class CommandRegistration:
    module: str
    name: str

    def load(self) -> ModuleType:
        return import_module(f"wgsextract_cli.cli.registration.{self.module}")

    def register(
        self,
        subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
        base_parser: argparse.ArgumentParser,
    ) -> None:
        self.load().register(subparsers, base_parser)


COMMAND_MODULES = tuple(
    CommandRegistration(
        name,
        {
            "examples": "example-genome",
            "pet": "pet-align",
            "report_issue": "report-issue",
            "report_delta": "report-delta",
        }.get(name, name),
    )
    for name in (
        "info",
        "deps",
        "examples",
        "bam",
        "fastq",
        "benchmark",
        "extract",
        "microarray",
        "raw",
        "lineage",
        "ancestry",
        "health",
        "call",
        "consensus",
        "annotate",
        "vcf",
        "cohort",
        "qc",
        "ref",
        "reads",
        "pet",
        "vep",
        "analyze",
        "sample",
        "mygenomes",
        "sign",
        "methylation",
        "report",
        "lookup",
        "report_delta",
        "report_issue",
        "serve",
    )
)
