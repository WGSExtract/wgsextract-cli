"""Input handling shared by the `health` alignment commands."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.alignment.samtools_commands import alignment_index
from wgsextract_cli.core.atomic_output import atomic_output, publication_lock
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.chromosomes import (
    accession_chromosome,
    chromosome_name,
    match_chromosome_name,
)
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.paths import absolute_path, expand_path, file_generation
from wgsextract_cli.core.pixi_tools import pixi_env_tool
from wgsextract_cli.core.read_scope import may_follow
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.result_files import (
    OUTSIDE_CALL_SOURCE_SUFFIX,
    fingerprint,
    manifest_dir_for,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    WGSExtractError,
    get_resource_threads,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    get_bam_header,
    resolve_reference,
    verify_paths_exist,
)

if TYPE_CHECKING:
    from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
    from wgsextract_cli.api._specs.health import _HealthTypingParams
    from wgsextract_cli.api._specs.qc import QcContaminationParams

_ALT_CONTIG = re.compile(r"^(?:chr)?(?P<chrom>[0-9XY]+)_\w+_alt$")


def require_index(path: str) -> None:
    """Typing reads regions of the input, which needs its index."""
    if not alignment_index(path):
        raise WGSExtractError(
            f"{path} needs an index (.bai/.crai): wgsextract reads index -i {path}"
        )


@dataclass(frozen=True)
class Alignment:
    path: str
    lengths: dict[str, int]
    build: str  # "hg19" or "hg38" ("" or another build only with any_build)
    chr_prefix: bool
    reference: str | None
    stem: str
    outdir: str
    threads: str
    header: str = ""
    purpose: str = "this command"
    requested_ref: str | None = None

    @property
    def is_cram(self) -> bool:
        return self.path.lower().endswith(".cram")

    @property
    def ref_opt(self) -> list[str]:
        return ["-T", self.reference] if self.reference else []

    def require_reference(self) -> str:
        if not self.reference:
            from wgsextract_cli.core.ref_library.needs import missing_reference_error

            raise missing_reference_error(
                self.purpose,
                input_path=self.path,
                header=self.header,
                ref=self.requested_ref,
            )
        return self.reference

    def contig(self, chrom: str) -> str:
        preferred = chromosome_name(chrom, prefixed=self.chr_prefix)
        return match_chromosome_name(preferred, self.lengths) or preferred

    def require_standard_names(self, tool: str) -> None:
        """Refuse accession names for a tool whose own files name chr1 or 1."""
        # Not the rCRS's: these tools read only the other chromosomes.
        name = next(
            (
                n
                for n in self.lengths
                if accession_chromosome(n) not in (None, "MT", "M")
            ),
            None,
        )
        if name:
            raise WGSExtractError(
                f"{tool} needs contigs named chr1 or 1; this input names them by "
                f"accession ({name})."
            )

    def alt_contigs(self, chrom: str) -> list[str]:
        """GRCh38 ALT contigs of a chromosome (e.g. chr22_KI270879v1_alt)."""
        return [
            name
            for name in self.lengths
            if (match := _ALT_CONTIG.match(name)) and match["chrom"] == chrom
        ]


def open_alignment(
    params: _HealthTypingParams | QcContaminationParams | AncestryAdmixtureParams,
    *,
    purpose: str = "this command",
    any_build: bool = False,
) -> Alignment:
    """The BAM/CRAM in ``input`` with its build, contig names and reference.
    The build must be GRCh37/hg19 or GRCh38 unless ``any_build`` (then it is
    "" when unknown); ``purpose`` names the command in that error."""
    path = expand_path(params.input)
    verify_paths_exist({"--input": path})
    if not path.lower().endswith((".bam", ".cram")):
        raise WGSExtractError("--input must be a BAM or CRAM file.")
    verify_dependencies(["samtools"])
    require_index(path)

    header = get_bam_header(path)
    if not header:
        raise WGSExtractError(f"Could not read the header of {path}.")
    lengths = header_contig_lengths(header)
    build = build_from_chr1_length(lengths) or ""
    if build not in ("hg19", "hg38") and not any_build:
        raise WGSExtractError(
            f"{path} isn't aligned to GRCh37/hg19 or GRCh38 (detected: "
            f"{build or 'unknown'}); {purpose} needs one of those."
        )

    ref = expand_path(params.ref) if params.ref else None
    if ref and not Path(ref).exists():
        raise WGSExtractError(f"Reference not found: {ref}")
    reference = resolve_reference(ref, calculate_bam_md5(path, header=header), path)
    if not (reference and Path(reference).is_file()):
        reference = None

    threads = get_resource_threads(params.threads)
    outdir = expand_path(params.outdir or absolute_path(path).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    aln = Alignment(
        path=path,
        lengths=lengths,
        build=build,
        chr_prefix="chr1" in lengths,
        reference=reference,
        stem=input_stem(path),
        outdir=outdir,
        threads=threads,
        header=header,
        purpose=purpose,
        requested_ref=ref,
    )
    if aln.is_cram:
        aln.require_reference()
    return aln


@dataclass(frozen=True)
class RepeatCall:
    """A `health repeats` call: repeat units per allele (none for a no-call),
    with each allele's confidence interval and supporting reads when the
    caller gives them, and the reads clipped at the repeat when they suggest
    an unsized expansion."""

    variant_id: str
    repeat_unit: str
    region: str
    alleles: tuple[int, ...]
    intervals: tuple[tuple[int, int], ...] | None
    coverage: float
    clipped_reads: int = 0
    allele_reads: tuple[int, ...] | None = None
    catalog_motifs: tuple[str, ...] = ()  # LongTR can size several motifs together.


def illumina_genome(aln: Alignment, tool: str) -> str:
    """The -g/--genome of Illumina's Cyrius and SMNCopyNumberCaller: 38, or
    19/37 for GRCh37 with/without "chr" names."""
    aln.require_standard_names(tool)
    if aln.build == "hg38":
        if not aln.chr_prefix:
            raise WGSExtractError(
                f"{tool} needs GRCh38 contigs named chr1, chr2, ... (its region "
                "files use them); this input names them 1, 2, ..."
            )
        return "38"
    return "19" if aln.chr_prefix else "37"


def env_tool(tool: str, env: str, note: str = "") -> list[str]:
    """Command running `tool` from its optional Pixi environment."""
    command = pixi_env_tool(tool)
    if not command:
        raise MissingDependencyError(
            f"{tool} runs from the optional `{env}` Pixi environment (Linux and "
            f"macOS), which isn't available: pixi install -e {env}{note}"
        )
    return _tool_command_parts(command)


def write_bed(path: str, regions: Iterable[tuple[str, int, int]]) -> str:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(f"{chrom}\t{start}\t{end}\n" for chrom, start, end in regions)
    return path


def _outside_call_receipt(path: Path) -> bytes | None:
    generation = file_generation(path)
    digest = fingerprint(path)
    if not digest or generation != file_generation(path):
        return None
    return f"{generation} {digest}\n".encode("ascii")


def write_outside_calls(path: str, calls: list[tuple[str, str]]) -> str | None:
    """A PharmCAT outside-call file (gene, diplotype), or None without calls."""
    output = Path(path)
    receipt = (
        manifest_dir_for(output.parent) / f".{output.name}{OUTSIDE_CALL_SOURCE_SUFFIX}"
    )
    if not calls and (not may_follow(receipt) or not receipt.is_file()):
        return None
    receipt.parent.mkdir(exist_ok=True)
    with publication_lock(receipt):
        if not calls:
            if (
                not receipt.is_symlink()
                and receipt.is_file()
                and may_follow(output)
                and not output.is_symlink()
                and output.is_file()
                and receipt.read_bytes() == _outside_call_receipt(output)
            ):
                output.unlink()
                receipt.unlink()
            return None
        # PharmCAT reads outside calls as UTF-8 (CYP2D6 copy numbers use "≥").
        with atomic_output(
            output, retire_indexes=False, preserve_permissions=True
        ) as staged:
            Path(staged).write_text(
                "".join(f"{gene}\t{diplotype}\n" for gene, diplotype in calls),
                encoding="utf-8",
                newline="\n",
            )
        if identity := _outside_call_receipt(output):
            with atomic_output(receipt, retire_indexes=False) as staged:
                Path(staged).write_bytes(identity)
    current_result().add_output(path, "pharmcat_outside_call")
    logging.info(
        f"PharmCAT outside call: {path} (wgsextract health pgx --outside-call)"
    )
    return path
