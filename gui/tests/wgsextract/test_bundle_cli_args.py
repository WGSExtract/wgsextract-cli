"""Checks that every wgsextract command the WGSExtract bundle can run parses.

Each page action, row action, data source and setup step is rendered with
representative values and run through the bundle's real POSIX wrapper scripts
against a fake Pixi that records the final `pixi run wgsextract ...` command
line. Those command lines are then parsed with the CLI's own argparse parser,
so a flag the CLI dropped or renamed fails here instead of in the app.

The parser check imports the CLI from this repository's `src/`, with the first
interpreter that has the CLI's dependencies: this one, the repository's Pixi
environment, the runtime setup installed for a dev run of the bundle, or the one behind a
`wgsextract` on PATH. Without one it is skipped locally and fails in CI.
Run with `python -m unittest discover -s tests/wgsextract`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE = REPO_ROOT / "examples" / "WGSExtract"
CLI_ROOT = REPO_ROOT.parent
CLI_ENV = {**os.environ, "PYTHONPATH": str(CLI_ROOT / "src")}
sys.path.insert(0, str(REPO_ROOT / "tools"))

from json_comments import loads_json_with_comments

PLACEHOLDER = re.compile(r"\{\{([^}]+)\}\}")

# Scripts that end in a `wgsextract` invocation, and scripts that never do.
CLI_SCRIPTS = {
    "bootstrap-reference-library.sh",
    "run-wgsextract.sh",
}
NON_CLI_SCRIPTS = {
    "bootstrap-wgsextract-config.sh",
    "check-preinstalled-pixi.sh",
    "check-xcode-command-line-tools.sh",
    "setup-wgsextract-pixi.sh",
    "uninstall-wgsextract.sh",
}

FAKE_PIXI = """#!/bin/sh
if [ "$1" = "run" ] && [ "$2" = "--no-install" ] && [ "$3" = "--frozen" ] &&
   [ "$4" = "--environment" ] && [ "$5" = "default" ] && [ "$6" = "python" ]; then
    shift 6
    exec __PYTHON__ "$@"
fi
for arg in "$@"; do printf '%s\\0' "$arg"; done > "$(dirname "$0")/../calls"
"""

# Runs inside the CLI's interpreter: reads argv lists on stdin and prints, per
# argv, null when it parses to a runnable command, else the problem: the
# argparse error, or an option the CLI documents as deprecated.
PARSE_CHECK = """
import argparse, contextlib, io, json, sys
from wgsextract_cli.api._params import from_namespace
from wgsextract_cli.api.reads import ExtractRegionParams
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.core.utils import UsageError

sys.argv[0] = "wgsextract"
parser, base_parser = build_parser()


def subparsers(command):
    for action in command._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def deprecated_options(argv):
    command = parser
    for token in argv:
        command = subparsers(command).get(token, command)
    return [
        token.split("=", 1)[0]
        for action in command._actions
        if "deprecated" in (action.help or "").lower()
        for token in argv
        if token.split("=", 1)[0] in action.option_strings
    ]


results = []
for argv in json.load(sys.stdin):
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            args, _ = parse_args(parser, base_parser, argv)
        if getattr(args, "_command", None) == "reads region":
            from_namespace(ExtractRegionParams, args)
    except SystemExit as error:
        lines = stderr.getvalue().strip().splitlines()
        results.append(lines[-1] if lines else f"argparse exited {error.code}")
        continue
    except UsageError as error:
        results.append(str(error))
        continue
    if not hasattr(args, "func"):
        results.append("not a runnable subcommand")
    elif deprecated := deprecated_options(argv):
        results.append(f"uses deprecated option(s) {', '.join(deprecated)}")
    else:
        results.append(None)
json.dump(results, sys.stdout)
"""


def _cli_python_candidates() -> Iterator[Path]:
    yield Path(sys.executable)
    yield CLI_ROOT / ".pixi/envs/default/bin/python"
    yield BUNDLE / "runtime/wgsextract-cli/app/.pixi/envs/default/bin/python"
    console_script = shutil.which("wgsextract")
    if not console_script:
        return
    try:
        first_line = Path(console_script).read_bytes().split(b"\n", 1)[0]
        if not first_line.startswith(b"#!"):
            return
        parts = shlex.split(first_line[2:].decode())
    except (OSError, UnicodeError, ValueError):
        return
    if not parts:
        return
    if Path(parts[0]).name == "env":
        if len(parts) < 2 or parts[1].startswith("-"):
            return
        interpreter = shutil.which(parts[1])
        if interpreter:
            yield Path(interpreter)
    else:
        yield Path(parts[0])


def find_cli_python() -> Path | None:
    """Return an interpreter that imports this repository's CLI, if any."""
    for candidate in _cli_python_candidates():
        if not candidate.is_file():
            continue
        try:
            probe = subprocess.run(
                [str(candidate), "-c", "import wgsextract_cli.cli.parser"],
                capture_output=True,
                env=CLI_ENV,
                check=False,
            )
        except OSError:
            continue
        if probe.returncode == 0:
            return candidate
    return None


class BundleSandbox:
    """A copy of the bundle scripts with a fake runtime installed, as setup does, in the app's data folder."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bundle = root / "bundle"
        # Its name has a space, as in ~/Library/Application Support on macOS.
        self.app_data = root / "App Data" / "WGSExtract-gui"
        shutil.copytree(BUNDLE / "scripts", self.bundle / "scripts")
        runtime = self.app_data / "runtime" / "wgsextract-cli"
        metadata = runtime / "app" / ".pixi" / "envs" / "default" / "conda-meta"
        metadata.mkdir(parents=True)
        (metadata / "pixi").write_text("{}")
        pixi = runtime / ".pixi" / "bin" / "pixi"
        pixi.parent.mkdir(parents=True)
        pixi.write_text(FAKE_PIXI.replace("__PYTHON__", shlex.quote(sys.executable)))
        pixi.chmod(0o755)
        self.calls = runtime / ".pixi" / "calls"
        # The shared bootstrap runs in Pixi's Python and calls the CLI's public
        # entrypoint; keep that runtime boundary fake, while executing the helper.
        package = runtime / "app" / "wgsextract_cli"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "main.py").write_text(
            "from pathlib import Path\n"
            "def main(args):\n"
            f"    Path({str(self.calls)!r}).write_bytes("
            "b'\\0'.join(arg.encode() for arg in ['run', '--no-install', '--frozen', '--environment', 'default', 'wgsextract', *args]) + b'\\0')\n"
        )
        self.fake_pythonpath = str(runtime / "app")
        self.values = self._representative_values()

    def _file(self, relative: str) -> str:
        path = self.root / "data" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return str(path)

    def _representative_values(self) -> dict[str, str]:
        return self._control_values() | self._explicit_values()

    def _explicit_values(self) -> dict[str, str]:
        data = self.root / "data"
        fasta = self._file("reference/genomes/hs38.fa.gz")
        bam = self._file("genomes/sample/sample.bam")
        vcf = self._file("genomes/sample/sample.vcf.gz")
        r1 = self._file("genomes/sample/sample_R1.fastq.gz")
        r2 = self._file("genomes/sample/sample_R2.fastq.gz")
        return {
            "bundleRoot": str(self.bundle),
            "bundleWorkspace": str(self.bundle),
            "bam_path": bam,
            "realign_bam": bam,
            "ref_path": str(data / "reference"),
            "ref_fasta": fasta,
            "realign_ref": fasta,
            "row.ref": fasta,
            "row.code": "hs38",
            "row.final": "hs38.fa.gz",
            "row.name": "multiqc",
            "row.tool": "multiqc",
            "row.build": "hg38",
            "row.release": "2.1.1",
            "row.aligner": "bwa",
            "row.split_dataset": "dbsnp",
            "row.split_build": "hg38",
            # My Genomes: an entry, one of its files, and a scan proposal's key.
            "row.id": "Joe Bloggs",
            "row.entry": "Joe Bloggs",
            "row.path": bam,
            "row.key": "jb12345",
            "mygenomes_view": "Joe Bloggs",
            "mygenomes_edit_id": "Joe Bloggs",
            "mygenomes_entry": "Joe Bloggs",
            "mygenomes_new_name": "Joe Bloggs",
            "mygenomes_set_name": "Joe Bloggs",
            "mygenomes_set_first_tested": "2021",
            "out_dir": str(data / "output"),
            "dataset_library": str(data / "datasets"),
            "reference_genome_library": str(data / "reference" / "genomes"),
            "vcf_path": vcf,
            "selectedPath.microarray_input_source": bam,
            "selectedPath.cfasta_input_source": bam,
            "selectedPath.admixture_input_source": bam,
            "selectedPath.pgs_input_source": vcf,
            "selectedPath.raw_pgs_source": vcf,
            "selectedPath.raw_origins_source": bam,
            "selectedPath.yfull_input_source": bam,
            "selectedPath.cfa_phase_child_source": bam,
            "pgs_trait": "height",
            "pgs_build": "GRCh38",
            "pgs_id": "PGS000018",
            "pgs_scoring_file": self._file("data/pgs_score.txt"),
            "pgs_sample": "sample",
            "pgs_min_match": "0.75",
            "pgs_download": "--download",
            "pgs_keep_ambiguous": "--keep-ambiguous",
            "pgs_plink2_check": "--plink2-check",
            "impute_chromosomes": "chr20",
            "impute_sample": "sample",
            "impute_build": "hg38",
            "impute_min_gp": "0.95",
            "impute_min_info": "0.8",
            "impute_merge_original": "--merge-original",
            "vcf_impute_chromosomes": "chr20",
            "vcf_impute_sample": "sample",
            "vcf_impute_min_gp": "0.95",
            "vcf_impute_min_info": "0.8",
            "raw_impute_file": self._file("data/chip.txt"),
            "raw_impute_merge_original": "--merge-original",
            "raw_impute_chromosomes": "chr20",
            "raw_impute_build": "hg38",
            "raw_impute_min_gp": "0.95",
            "raw_impute_min_info": "0.8",
            "vcf_child": vcf,
            "vcf_mother": vcf,
            "vcf_father": vcf,
            "vcf_ann_vcf": vcf,
            "vep_input_vcf": vcf,
            "library.annotationVcfArgument": vcf,
            "library.spliceaiFile": self._file("reference/spliceai.vcf.gz"),
            "library.alphamissenseFile": self._file("reference/alphamissense.tsv.gz"),
            "library.pharmgkbFile": self._file("reference/pharmgkb.tsv"),
            "fastq_r1": r1,
            "fastq_r2": r2,
            "pet_fastq_r1": r1,
            "pet_fastq_r2": r2,
            "yleaf_pos": self._file("tools/yleaf_positions.txt"),
            "yleaf_tree": "isogg",
            "yleaf_ancient": "--ancient",
            "yleaf_no_ref_inference": "--no-ref-inference",
            "haplogrep_path": self._file("tools/haplogrep"),
            "haplogrep_closest": "1",
            "merge_vcf_output": self._file("out/merged.vcf.gz"),
            "vcf_region": "chrM:1-16569",
            "extract_region": "chrM",
            "vcf_gene": "BRCA1",
            "vcf_filter_expr": "QUAL>30",
            # A single dash-leading word must not be parsed as an option.
            "vcf_vep_args": "--everything",
            "extract_extra": "0.25",
            "cram_version": "3.0",
            "fastq_output_format": "BAM",
            "pet_output_format": "CRAM",
            "pet_species": "dog",
            "microarray_formats": "23andme_v5,ancestry_v2",
            "microarray_min_gq": "20",
            "microarray_min_dp": "5",
            "microarray_strand_ambiguous": "no-call",
            "microarray_resolve_rsids": "--resolve-rsids",
            "microarray_absent_no_call": "--no-assume-hom-ref",
            "microarray_exclude_filtered": "--exclude-filtered",
            "microarray_call_reasons": "--call-reasons",
            "aadr_sample_id": "research_sample",
            "aadr_sex": "U",
            "indel_format": "myheritage_v3",
            "indel_manifest": self._file("manifests/matching chip.csv"),
            "extract_formats": "fasta,bam,vcf",
            "extract_poz": "--poz",
            "extract_ybrowse": "--ybrowse",
            "extract_y_scope": "--y-scope=associated",
            "extract_unmapped_fastq": "--fastq",
            "lineage_tree_links": "--tree-links",
            "realign_keep_fastq": "--keep-fastq",
            "gatk_scatter": "--scatter",
            "multiqc_input": self._file("reports/sample_fastqc.zip"),
            "multiqc_directory": str(data / "reports"),
            "multiqc_force": "--force",
            "fastqc_multiqc": "--multiqc",
            "deepvariant_model": "ONT_R104",
            "sv_tandem_repeats": self._file("reference/repeats.bed"),
            "clair3_model": "r1041_e82_400bps_sup_v500",
            "methylation_context": "cpg",
            "methylation_5hmc": "--5hmc",
            "methylation_combine_strands": "--no-combine-strands",
            "y_str_panel": "Y-37",
            "vcf_table_sample": "sample",
            "vcf_table_all_alleles": "--all-alleles",
            "vcf_table_no_sqlite": "--no-sqlite",
            "report_last_failed": "--last-failed",
            "report_description": "It stopped",
            # The Advanced-mode options.
            "align_platform": "illumina",
            "alphamissense_min_score": "0.5",
            "annotation_build": "hg38",
            "bam_region": "chrM",
            "batch_directory": str(data / "genomes"),
            "cadd_file": self._file("reference/cadd.tsv.gz"),
            "chain_annotations": "clinvar,revel",
            "chain_annotations_basic": "clinvar,gnomad,vep",
            "chip_file": self._file("manifests/chip.txt"),
            "clinvar_file": self._file("reference/clinvar.vcf.gz"),
            "cnv_ploidy": "2",
            "comp_vcf_inputs": vcf,
            "coverage_by": self._file("reference/targets.bed"),
            "coverage_region": "chrY:10000-20000",
            "deepvariant_no_resume": "--no-resume",
            "example_tag": "smallest",
            "extract_gene": "BRCA1",
            "fasta_region": "chrM",
            "gatk_gpu": "--gpu",
            "gerp_file": self._file("reference/gerp.bw"),
            "gnomad_file": self._file("reference/gnomad.vcf.gz"),
            "gnomad_release": "4.1",
            "haplogrep_tree": "phylotree-rcrs",
            "hla_index": self._file("reference/hla.idx"),
            "info_table_format": "tsv",
            "lineage_build": "hg38",
            "methylation_format": "tsv",
            "selectedPath.microarray_input_source.for.vcf_path.microarray_sample": "sample",
            "panel_genes": "CYP2D6,HLA-A",
            "pharmcat_dir": str(data / "tools" / "pharmcat"),
            "phase_region": "chrM",
            "phylop_file": self._file("reference/phylop.tsv.gz"),
            "qc_min_depth": "10",
            "realign_format": "CRAM",
            "ref_index_aligner": "bwa",
            "ref_url": "https://example.org/genome.fa.gz",
            "repair_bam_output": str(data / "output" / "fixed.bam"),
            "repair_vcf_output": str(data / "output" / "fixed.vcf.gz"),
            "report_title": "It stopped early",
            "report_workspace": str(data / "genomes" / "sample"),
            "revel_file": self._file("reference/revel.tsv.gz"),
            "sample_workspace": str(data / "genomes" / "sample"),
            "sign_manifest": self._file("output/manifest.json"),
            "sign_path": vcf,
            "str_catalog": self._file("reference/str_catalog.json"),
            "trio_mode": "denovo",
            "trio_vcf_input": vcf,
            "ubam_sample": "sample",
            "vcf_annotate_cols": "ID,INFO/HG",
            "vcf_path.extra": self._file("input/extra.vcf.gz"),
            "vcf_table_format": "tsv",
            "vep_assembly": "GRCh38",
            "vep_species": "homo_sapiens",
            "ybrowse_snapshot": self._file("reference/ybrowse.vcf.gz"),
            "yleaf_base_majority": "90",
            "yleaf_base_quality": "20",
            "yleaf_min_reads": "10",
            "yleaf_min_score": "0.95",
            "ystr_min_fraction": "0.6",
            "ystr_min_mapq": "20",
            "ystr_min_reads": "2",
            "trio_min_depth": "15",
            "vep_cache_version": "116",
            "vep_region": "chrM",
            "vep_ploidy": "human",
            "align_sample": "sample",
            "realign_sample": "sample",
            "deepvariant_batch_size": "256",
            "panel_pad_kb": "100",
            "ubam_library": "lib1",
            "basecall_model": "sup",
            "basecall_modified_bases": "5mCG_5hmCG",
            "basecall_device": "cpu",
            "coverage_min_depth": "30",
            "bam_gene": "BRCA1",
            "unalign_se": str(data / "output" / "single.fastq.gz"),
            "merge_output": str(data / "output" / "merged.bam"),
            "merge_sample": "sample",
            "raw_merge_output": "merged_kit.txt",
            "cfa_region": "chr21:1-1000",
            "vcf_cfasta_region": "chr21:1-1000",
            "vcf_cfasta_uncalled": "n",
            "cfasta_compare_region": "chr21:1-1000",
            "compare_region": "chr21:1-1000",
            "compare_sections": "segments,snps",
            "compare_min_cm": "7",
            "compare_min_snps": "300",
            "compare_prevent_hard_breaks": "--prevent-hard-breaks",
            "cfa_phase_region": "chr21:1-1000",
            "cfa_min_dp": "10",
            "admixture_bootstrap": "50",
            "admixture_build": "hg38",
            "admixture_sample": "NA12878",
            "cfa_min_gq": "20",
            "cfa_haploid_contigs": "chrY,chrM",
            "vep_version": "116",
            "microarray_region": "chrM",
            "report_log_lines": "40",
            "report_max_url_length": "8000",
            "gnomad_max_af": "0.01",
            "revel_min_score": "0.5",
            "cadd_min_score": "20",
            "gerp_min_score": "2.0",
            "phylop_min_score": "2.0",
            "confidence_depth_low": "10",
            "confidence_depth_high": "20",
            "confidence_gq_low": "20",
            "confidence_gq_high": "30",
            "fasta_sample": "sample",
            "report_gene_list": "acmg-sf-3.3",
            "sign_identity": "user@example.org",
            # The rows checked in a selectable list: one value per line.
            "mygenomes_entry_files_selected.all": f"{bam}\n{vcf}",
            "mygenomes_proposals_selected.all": "entry:sample\nentry:other",
            "lastResultDocumentPath": str(self.bundle / ".last-results" / "last.json"),
            "lastFailedResultDocumentPath": str(
                self.bundle / ".last-results" / "last-failed.json"
            ),
        }

    def _control_values(self) -> dict[str, str]:
        """A value for each dropdown, checkbox group and path the pages define:
        a dropdown's first real option, a checkbox's first flag, and a file or
        folder. Free-text fields need the explicit values above."""
        values: dict[str, str] = {}
        manifest = load_json(BUNDLE / "manifest.json")
        for page_file in manifest["pages"]:
            for control in _controls(_load_page(page_file)):
                name, kind = control["id"], control.get("kind")
                options = [o["id"] for o in control.get("options", []) if o.get("id")]
                if kind in ("dropdown", "checkboxGroup") and options:
                    values.setdefault(name, options[0])
                elif kind == "path" and control.get("pathType") == "directory":
                    folder = self.root / "data" / "folders" / name
                    folder.mkdir(parents=True, exist_ok=True)
                    values.setdefault(name, str(folder))
                elif kind == "path":
                    first = self._file(f"files/{name}.txt")
                    values.setdefault(name, first)
                    if control.get("multiple") is True:
                        second = self._file(f"files/{name}_2.txt")
                        values.setdefault(f"{name}.extra", second)
                        values.setdefault(f"{name}.all", f"{first}\n{second}")
        return values

    def render(self, value: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1).strip()
            if name not in self.values:
                raise KeyError(f"no representative value for {{{{{name}}}}}")
            return self.values[name]

        return PLACEHOLDER.sub(replace, value)

    def run_cli_script(self, script: str, args: list[str]) -> list[str]:
        """Run a POSIX wrapper and return the argv it passed to wgsextract."""
        self.calls.unlink(missing_ok=True)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "WGSEXTRACT_GUI_BUNDLE_WORKSPACE": str(self.bundle),
            "WGSEXTRACT_GUI_APP_DATA": str(self.app_data),
            "PYTHONPATH": self.fake_pythonpath,
        }
        result = subprocess.run(
            ["/bin/sh", str(self.bundle / "scripts" / "posix" / script), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=self.bundle,
            check=False,
        )
        if result.returncode != 0 or not self.calls.is_file():
            raise AssertionError(
                f"{script} exited {result.returncode} without running Pixi:\n{result.stderr}"
            )
        argv = self.calls.read_bytes().split(b"\0")[:-1]
        call = [arg.decode() for arg in argv]
        if call[:6] != [
            "run",
            "--no-install",
            "--frozen",
            "--environment",
            "default",
            "wgsextract",
        ]:
            raise AssertionError(
                f"{script} ran `pixi {' '.join(call)}`, not wgsextract"
            )
        # The runtime must use the workspace's settings, never the user's config.
        config = ["--config", str(self.bundle / "config.toml")]
        if call[6:8] != config:
            raise AssertionError(f"{script} did not pass {' '.join(config)}: {call}")
        return call[8:]


def load_json(path: Path) -> dict:
    return loads_json_with_comments(path.read_text(encoding="utf-8"))


def _controls(node: object) -> Iterator[dict]:
    """Every control (and config setting) with an id and a kind, at any depth."""
    if isinstance(node, dict):
        if "id" in node and "kind" in node:
            yield node
        for value in node.values():
            yield from _controls(value)
    elif isinstance(node, list):
        for value in node:
            yield from _controls(value)


def script_name(path: str) -> str:
    return path.replace("{{bundleRoot}}/", "").removeprefix("scripts/")


# Option pairs the CLI accepts only one of.
EXCLUSIVE_FLAGS = (
    ("--tree", "--tree-file"),
    ("--public-key", "--allowed-signers"),
    ("--trait", "--pgs-id"),
)


def _load_page(page_file: str) -> dict:
    """Load a bundle page JSON, expanding any ``sectionInclude`` entries."""
    page = load_json(BUNDLE / "pages" / page_file)
    if not isinstance(page.get("sections"), list):
        return page
    expanded: list[dict] = []
    for item in page["sections"]:
        if isinstance(item, dict) and isinstance(item.get("sectionInclude"), str):
            raw = (BUNDLE / "sections" / item["sectionInclude"]).read_text(
                encoding="utf-8"
            )
            for key, value in (item.get("includeParams") or {}).items():
                raw = raw.replace(f"{{{{@{key}}}}}", str(value))
            parsed = json.loads(raw)
            sections = parsed if isinstance(parsed, list) else [parsed]
            extra_controls = item.get("parentControls")
            if isinstance(extra_controls, list) and extra_controls and sections:
                sections[0]["controls"] = list(
                    sections[0].get("controls") or []
                ) + list(extra_controls)
            expanded.extend(sections)
        else:
            expanded.append(item)
    page["sections"] = expanded
    return page


def data_source_arguments(source: dict) -> list[str]:
    """A data source's arguments with all its optional groups."""
    groups = source.get("optionalArguments", [])
    return source.get("arguments", []) + [arg for group in groups for arg in group]


def bundle_commands() -> Iterator[tuple[str, str, list[str]]]:
    """Yield (label, script, arguments) for everything the bundle can run.

    Include optional groups so every flag is checked, splitting a command into
    separate invocations when some groups cannot be used together.
    """
    manifest = load_json(BUNDLE / "manifest.json")
    for phase in ("setup", "uninstall"):
        for step in manifest.get(phase, {}).get("steps", []):
            if step["kind"] == "setupScript":
                yield (
                    f"{phase}:{step['id']}",
                    script_name(step["value"]),
                    step.get("arguments", []),
                )
    for page_file in manifest["pages"]:
        page = _load_page(page_file)
        for section in page.get("sections", []):
            label = f"{page['id']}/{section['id']}"
            if source := section.get("dataSource"):
                yield (
                    f"{label}:dataSource",
                    script_name(source["path"]),
                    data_source_arguments(source),
                )
            actions = list(section.get("actions", []))
            for control in section.get("controls", []):
                if source := control.get("dataSource"):
                    yield (
                        f"{label}/{control['id']}:dataSource",
                        script_name(source["path"]),
                        data_source_arguments(source),
                    )
                for setting in control.get("settings", []):
                    if source := setting.get("dataSource"):
                        yield (
                            f"{label}/{setting['id']}:dataSource",
                            script_name(source["path"]),
                            data_source_arguments(source),
                        )
                actions += control.get("rowActions", [])
            for action in actions:
                command = action.get("command")
                if not command:
                    continue
                groups = command.get("optionalArguments", [])
                flags = {group[0] for group in groups if group}
                pairs = [pair for pair in EXCLUSIVE_FLAGS if set(pair) <= flags]
                omit: list[tuple[str, ...]] = [
                    (pair[i],) for pair in pairs for i in (0, 1)
                ] or [()]
                if {
                    "{{extract_y_scope}}",
                    "{{extract_poz}}",
                    "{{extract_ybrowse}}",
                } <= flags:
                    omit = [
                        ("{{extract_y_scope}}",),
                        ("{{extract_poz}}", "{{extract_ybrowse}}"),
                    ]
                for left_out in omit:
                    arguments = command.get("arguments", []) + [
                        argument
                        for group in groups
                        if not group or group[0] not in left_out
                        for argument in group
                    ]
                    yield (
                        f"{label}:{action['id']}"
                        + (f" without {', '.join(left_out)}" if left_out else ""),
                        script_name(command["executable"]),
                        arguments,
                    )


class BundleCommandTests(unittest.TestCase):
    _rendered_invocations: tuple[tuple[str, list[str]], ...] | None = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._rendered_invocations = None

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="wgsextract-bundle-")
        if self._testMethodName in {
            "test_bundle_commands_render_and_reach_wgsextract",
            "test_bundle_commands_parse_with_current_cli",
        }:
            self.addClassCleanup(temp.cleanup)
        else:
            self.addCleanup(temp.cleanup)
        self.sandbox = BundleSandbox(Path(temp.name))

    def cli_invocations(self) -> list[tuple[str, list[str]]]:
        cached = type(self)._rendered_invocations
        if cached is not None:
            return list(cached)
        invocations = []
        for label, script, arguments in bundle_commands():
            with self.subTest(command=label):
                self.assertIn(
                    script,
                    CLI_SCRIPTS | NON_CLI_SCRIPTS,
                    f"classify {script} in CLI_SCRIPTS or NON_CLI_SCRIPTS",
                )
                rendered: list[str] = []
                for argument in arguments:
                    stripped = argument.strip()
                    if stripped.startswith("{{") and stripped.endswith(".all}}"):
                        rendered.extend(self.sandbox.render(argument).splitlines())
                    else:
                        rendered.append(self.sandbox.render(argument))
                if script in CLI_SCRIPTS:
                    invocations.append(
                        (label, self.sandbox.run_cli_script(script, rendered))
                    )
        type(self)._rendered_invocations = tuple(invocations)
        return invocations

    def test_bundle_commands_render_and_reach_wgsextract(self) -> None:
        invocations = self.cli_invocations()
        if find_cli_python() is None:
            self.assertGreater(len(invocations), 40)

    @unittest.skipUnless(os.name != "nt" and Path("/bin/sh").is_file(), "POSIX wrapper")
    def test_1506_installed_cli_runs_without_pixi(self) -> None:
        sandbox = self.sandbox
        runtime = sandbox.app_data / "runtime" / "wgsextract-cli"
        app = runtime / "app"
        prefix = app / ".pixi" / "envs" / "default"
        venv.EnvBuilder(symlinks=True).create(prefix)
        python = prefix / "bin" / "python"
        scripts = sandbox.bundle / "scripts"
        pixi = runtime / ".pixi" / "bin" / "pixi"
        fallback_pixi = pixi.read_bytes()
        hook = {
            "environment_variables": {
                "CONDA_PREFIX": str(prefix),
                "PATH": f"{prefix / 'bin'}:/does-not-exist",
            }
        }
        # Windows PowerShell can prefix the piped JSON with a UTF-8 BOM.
        hook_text = shlex.quote("\ufeff" + json.dumps(hook))
        pixi.write_text(f"#!/bin/sh\nprintf '%s' {hook_text}\n", encoding="utf-8")
        subprocess.run(
            [
                "/bin/sh",
                str(scripts / "posix" / "run-wgsextract-env.sh"),
                "--cache-activation",
            ],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(sandbox.root),
                "WGSEXTRACT_GUI_APP_DATA": str(sandbox.app_data),
            },
            cwd=app,
            check=True,
        )
        cache = app / ".pixi" / "wgsextract-activation.json"
        activation = cache.read_bytes()
        cache.write_text("{ broken cache")
        # A stale cache is an optimization failure, not a command failure.
        pixi.write_bytes(fallback_pixi)
        sandbox.run_cli_script("run-wgsextract.sh", ["--version"])
        cache.write_bytes(activation)
        pixi.unlink()
        (app / "wgsextract_cli" / "main.py").write_text(
            "import sys\n"
            "assert 'subprocess' not in sys.modules\n"
            "import os, shutil\n"
            "def main():\n"
            "    print(shutil.which('python'))\n"
            "    print(os.environ['CONDA_PREFIX'])\n"
            "    print(sys.argv[-1])\n"
            "    raise SystemExit(9)\n"
        )
        result = subprocess.run(
            [
                "/bin/sh",
                str(scripts / "posix" / "run-wgsextract.sh"),
                "argument with spaces",
            ],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(sandbox.root),
                "WGSEXTRACT_GUI_APP_DATA": str(sandbox.app_data),
                "WGSEXTRACT_GUI_BUNDLE_WORKSPACE": str(sandbox.bundle),
                "WGSEXTRACT_APP_DIR": str(app.relative_to(sandbox.root)),
                "PYTHONPATH": str(app),
            },
            cwd=sandbox.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 9, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [str(python), str(prefix), "argument with spaces"],
        )

    def test_bundle_commands_parse_with_current_cli(self) -> None:
        python = find_cli_python()
        if python is None:
            message = (
                f"no Python can import the CLI from {CLI_ROOT / 'src'}: install its "
                "dependencies (`pip install -e .` or `pixi install` at the repository root)"
            )
            if os.environ.get("CI"):
                self.fail(message)
            self.skipTest(message)
        invocations = self.cli_invocations()
        self.assertGreater(len(invocations), 40)
        invocations.append(
            (
                "confirmed low-data setup",
                self.sandbox.run_cli_script(
                    "bootstrap-reference-library.sh",
                    ["--allow-large-download", "--network", "low"],
                ),
            )
        )
        result = subprocess.run(
            [str(python), "-c", PARSE_CHECK],
            input=json.dumps(
                [["--config", "settings.toml", *argv] for _, argv in invocations]
            ),
            capture_output=True,
            text=True,
            env={**CLI_ENV, "HOME": str(self.sandbox.root)},
            check=True,
        )
        for (label, argv), error in zip(
            invocations, json.loads(result.stdout), strict=True
        ):
            with self.subTest(command=label):
                self.assertIsNone(error, f"wgsextract {' '.join(argv)}")


class InterpreterProbeTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX executable-only script")
    def test_working_python_precedes_unreadable_console_script(self):
        from unittest.mock import patch

        probe = subprocess.run(
            [sys.executable, "-c", "import wgsextract_cli.cli.parser"],
            capture_output=True,
            env=CLI_ENV,
            check=False,
        )
        if probe.returncode:
            message = "the current Python cannot import the repository CLI"
            if os.environ.get("CI"):
                self.fail(message)
            self.skipTest(message)
        with tempfile.TemporaryDirectory() as folder:
            shim = Path(folder) / "wgsextract"
            shim.write_text("#!/usr/bin/env python3\n")
            shim.chmod(0o111)
            try:
                with patch.dict(
                    os.environ, PATH=folder + os.pathsep + os.environ["PATH"]
                ):
                    self.assertEqual(find_cli_python(), Path(sys.executable))
            finally:
                shim.chmod(0o600)


if __name__ == "__main__":
    unittest.main()
