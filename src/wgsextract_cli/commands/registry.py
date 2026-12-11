from __future__ import annotations

import argparse
from dataclasses import dataclass
from importlib import import_module
from types import ModuleType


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
        "repair",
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

CORE = "core"
SETUP = "setup"
ADVANCED = "advanced"
TIERS = (CORE, SETUP, ADVANCED)


@dataclass(frozen=True)
class CommandTier:
    """A top-level command's tier and the plain-language summary shown for it
    in 'wgsextract --help'."""

    name: str
    tier: str
    summary: str


# Top-level commands by tier. The core tier is the consumer journey, in the
# order a typical user takes it; top-level help and the generated command
# reference list commands in this order. Tools that are optional, hard to
# install on some platforms or need their own Pixi environment are advanced.
COMMAND_TIERS: tuple[CommandTier, ...] = (
    CommandTier(
        "info",
        CORE,
        "Describe a BAM/CRAM, FASTQ, VCF or raw-data file.",
    ),
    CommandTier(
        "microarray",
        CORE,
        "Make 23andMe/AncestryDNA-style raw-data files to upload.",
    ),
    CommandTier(
        "lineage",
        CORE,
        "Find your paternal (Y-DNA) and maternal (mtDNA) haplogroups.",
    ),
    CommandTier(
        "extract",
        CORE,
        "Copy Y, mtDNA, unmapped or one region's reads to a file.",
    ),
    CommandTier(
        "reads",
        CORE,
        "Align, realign, basecall, sort, index and archive reads.",
    ),
    CommandTier("call", CORE, "Call variants, phase calls or impute genotypes."),
    CommandTier("consensus", CORE, "Make consensus sequences or reconstruct a gVCF."),
    CommandTier("annotate", CORE, "Add evidence to variant calls."),
    CommandTier("vcf", CORE, "Inspect, filter, repair and export variant files."),
    CommandTier("vep", SETUP, "Download, verify and delete VEP caches."),
    CommandTier(
        "report",
        CORE,
        "Summarise a sample's results in one local HTML report.",
    ),
    CommandTier(
        "ref", SETUP, "Download and check reference genomes and annotation data."
    ),
    CommandTier("deps", SETUP, "Check, install and remove the external tools."),
    CommandTier(
        "example-genome", SETUP, "Download public example genomes to practise on."
    ),
    CommandTier(
        "mygenomes",
        SETUP,
        "Catalog each tester's lab results and outputs.",
    ),
    CommandTier(
        "sample",
        SETUP,
        "Show recorded sample facts; correct sex or platform.",
    ),
    CommandTier("config", SETUP, "Show the settings in use and the config.toml path."),
    CommandTier(
        "report-issue",
        SETUP,
        "Report a problem: a redacted, pre-filled GitHub bug report.",
    ),
    CommandTier("help", SETUP, "List every command, or explain one: 'help vcf snp'."),
    CommandTier("bam", ADVANCED, "Convert, unalign and identify BAM/CRAM files."),
    CommandTier(
        "ancestry", ADVANCED, "Admixture, relatedness and runs of homozygosity."
    ),
    CommandTier(
        "health",
        ADVANCED,
        "Research-only clinical, PGx, gene and panel analyses.",
    ),
    CommandTier("qc", ADVANCED, "Read and VCF quality reports; fake test data."),
    CommandTier("fastq", ADVANCED, "Describe and merge FASTQ files by lane and run."),
    CommandTier(
        "raw",
        ADVANCED,
        "Inspect, compare and phase diploid FASTA (.dfna) files.",
    ),
    CommandTier("cohort", ADVANCED, "Summarize variants across a local cohort."),
    CommandTier("repair", ADVANCED, "Fix FTDNA VCF formatting problems."),
    CommandTier(
        "analyze", ADVANCED, "Run several analyses in one go, for one or many genomes."
    ),
    CommandTier(
        "methylation",
        ADVANCED,
        "5mC/5hmC methylation from Nanopore and PacBio reads.",
    ),
    CommandTier(
        "pet-align", ADVANCED, "Align and call variants for a cat or dog genome."
    ),
    CommandTier("sign", ADVANCED, "Checksum and sign output files; verify them."),
    CommandTier(
        "lookup",
        ADVANCED,
        "Genotype and evidence at an rsID, locus or gene.",
    ),
    CommandTier(
        "report-delta",
        ADVANCED,
        "What changed between two reports: findings, releases.",
    ),
    CommandTier("benchmark", ADVANCED, "Time the main workflows on test data."),
    CommandTier(
        "serve", ADVANCED, "Local HTTP/JSON and MCP server for apps and AI agents."
    ),
)

# Subcommands whose tier differs from their command group's: specialist,
# optional or hard-to-install tools inside the core groups.
ADVANCED_SUBCOMMANDS = frozenset(
    {
        "reads basecall",
        "reads sort",
        "reads unsort",
        "reads index",
        "reads unindex",
        "reads merge",
        "reads split",
        "reads subset",
        "reads repair",
        "reads archive",
        "reads restore",
        "lineage y-private",
        "vcf freebayes",
        "vcf gatk",
        "vcf deepvariant",
        "vcf clair3",
        "vcf clair3-onnx",
        "call phase",
        "call impute",
        "call cnv",
        "call sv",
        "vcf trio",
        "consensus apply",
        "consensus dfasta",
        "consensus to-gvcf",
        "annotate chain",
        "annotate cadd",
        "annotate gerp",
        "annotate spliceai",
        "annotate alphamissense",
        "annotate phylop",
    }
)


@dataclass(frozen=True)
class Deprecation:
    """A command that still works but warns, naming its replacement; it is
    removed in ``remove_in`` (one minor release after it is deprecated).
    ``bare`` deprecates only running a group without a subcommand; the group
    and its subcommands stay."""

    path: str
    replacement: str
    remove_in: str
    bare: bool = False


# Commands on their way out. Help and the generated docs list them as
# deprecated, and running one warns.
DEPRECATIONS: tuple[Deprecation, ...] = ()
DEPRECATED = {deprecation.path: deprecation for deprecation in DEPRECATIONS}


@dataclass(frozen=True)
class Journey:
    """A starting point ("I have ...") and the commands to run from it, in
    order. Each step is (command path, what it gives you)."""

    have: str
    steps: tuple[tuple[str, str], ...]


_THEN_VARIANTS = (
    ("vcf snp", "call SNPs into a VCF"),
    ("annotate vep", "predict each variant's effect on genes"),
    ("report", "summarise everything in one HTML report"),
)

# The documentation's "start from what you have" paths: generated into
# the site's command reference and CLI page. Steps are core or setup commands.
JOURNEYS: tuple[Journey, ...] = (
    Journey(
        "Nothing yet (a first run)",
        (
            ("deps check", "check that the external tools are installed"),
            ("ref bootstrap", "download the small shared files, e.g. liftover chains"),
            ("ref library", "download a reference genome"),
            ("example-genome download", "get a public example genome to practise on"),
        ),
    ),
    Journey(
        "A BAM or CRAM from a sequencing service (Nebula, Dante Labs, "
        "Sequencing.com, ...)",
        (
            ("info", "check the reference build, file health and coverage"),
            ("microarray", "make 23andMe/AncestryDNA-style files to upload"),
            ("lineage y", "find the paternal haplogroup"),
            ("lineage mt", "find the maternal haplogroup"),
            *_THEN_VARIANTS,
        ),
    ),
    Journey(
        "A BAM or CRAM on the wrong build (hg19 when you want hg38, or the reverse)",
        (
            ("info", "see which build it is"),
            ("reads realign", "re-map it to the other build"),
            ("info", "check the new file, then continue as above"),
        ),
    ),
    Journey(
        "FASTQ files (raw reads)",
        (
            ("info", "see the layout, read count, read length and platform"),
            ("reads align", "map the reads to a reference, making a BAM/CRAM"),
            ("info", "check the result, then continue as for a BAM/CRAM"),
        ),
    ),
    Journey(
        "A VCF (from a provider or another pipeline)",
        (
            ("info", "see its build, samples and record counts"),
            ("vcf repair", "fix its compression, sorting, contig names and index"),
            ("annotate clinvar", "add ClinVar clinical significance"),
            ("vcf filter", "keep a gene, region or quality range"),
            ("annotate vep", "predict each variant's effect on genes"),
            ("vcf export", "one row per variant, for spreadsheets and SQL"),
        ),
    ),
    Journey(
        "A consumer raw-data file (23andMe, AncestryDNA, ...)",
        (("info", "identify the vendor, chip and revision"),),
    ),
)

_TOP_LEVEL = {command.name: command for command in COMMAND_TIERS}


def command_tier(path: str) -> str:
    """The tier of a command path such as "vcf snp"."""
    if path in ADVANCED_SUBCOMMANDS:
        return ADVANCED
    top = path.split(" ", 1)[0]
    if top not in _TOP_LEVEL:
        raise KeyError(f"No tier for command '{top}'; add it to COMMAND_TIERS.")
    return _TOP_LEVEL[top].tier
