"""The reference data a command line needs and the library lacks.

``wgsextract tools needs`` answers this before a command runs, so the desktop
app can offer to install a missing reference genome or annotation file
instead of starting a run that would fail (or, like ``info`` on a CRAM, finish
without the read-based numbers).

A command needs the reference genome its BAM/CRAM ``--input`` was aligned to
when it decodes a CRAM's reads, or when it calls variants or otherwise reads
the reference sequence (``GENOME_COMMANDS``). The genome is named from the
input header's sequence-dictionary signature and the reference catalog, which
also gives the code ``ref get`` takes. VCF annotation commands
need their annotation data file (``ANNOTATION_COMMANDS``).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.chromosomes import has_chr_prefix
from wgsextract_cli.core.file_probes import optional_probe
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import is_fasta_path, read_fai_lengths

# Commands that read the reference sequence even for a BAM: variant calling,
# consensus sequences, typing and the like.
GENOME_COMMANDS = frozenset(
    {
        "workflow run",
        "ancestry admixture",
        "consensus mt",
        "call mt",
        "call y",
        "lineage mt",
        "methylation pileup",
        "microarray make",
        "qc contamination",
        "consensus cfasta",
        "consensus hfasta",
        "health cyp2d6",
        "health repeats",
        "call all",
        "call small",
        "call cnv",
        "call phase",
        "call sv",
    }
)

# Commands whose --vcf-input requires the VCF's matching reference FASTA.
VCF_GENOME_COMMANDS = frozenset(
    {
        "consensus apply",
    }
)

# Commands that take both a BAM/CRAM ``--input`` and a separate ``--vcf-input``
# rather than reading a VCF in place of ``--input``.
ALIGNMENT_AND_VCF_COMMANDS = frozenset({"lookup gene"})

# Commands whose --input is a BAM/CRAM they read only the header or index of,
# or not at all, so a CRAM's reference isn't needed.
HEADER_ONLY_COMMANDS = frozenset(
    {
        "inspect build",
        "reads index",
        "reads unindex",
        "library facts show",
        "library facts set",
        "library facts unset",
        "report make",
    }
)


@dataclass(frozen=True)
class Annotation:
    attribute: str  # ReferenceLibrary attribute holding the installed file
    option: str | None  # the command's own option naming a file instead
    resource: str  # `wgsextract data get <resource>` installs it
    name: str  # shown to people
    per_build: bool = False  # the install takes --build
    builds: tuple[str, ...] = ("hg19", "hg38")
    requires_fasta: bool = False  # the annotator refuses to run without one


ANNOTATION_COMMANDS = {
    "annotate clinvar": Annotation(
        "clinvar_vcf", "clinvar_file", "clinvar", "ClinVar", requires_fasta=True
    ),
    "annotate revel": Annotation("revel_file", "revel_file", "revel", "REVEL"),
    "annotate cadd": Annotation(
        "cadd_file", "cadd_file", "cadd", "CADD", per_build=True
    ),
    "annotate gerp": Annotation(
        "gerp_file", "gerp_file", "gerp", "GERP", per_build=True
    ),
    "annotate phylop": Annotation(
        "phylop_file", "phylop_file", "phylop", "PhyloP", per_build=True
    ),
    "annotate gnomad": Annotation("gnomad_vcf", "gnomad_file", "gnomad", "gnomAD"),
    "annotate spliceai": Annotation(
        "spliceai_vcf", "spliceai_file", "spliceai", "SpliceAI", builds=("hg38",)
    ),
    "annotate alphamissense": Annotation(
        "alphamissense_vcf", "am_file", "alphamissense", "AlphaMissense"
    ),
    "annotate pharmgkb": Annotation(
        "pharmgkb_vcf", "pharmgkb_file", "pharmgkb", "PharmGKB", builds=("hg38",)
    ),
    "annotate regulatory": Annotation(
        "regulatory_file",
        None,
        "regulatory",
        "ENCODE SCREEN cCRE Registry v4",
        per_build=True,
        builds=("hg38",),
    ),
    "annotate gtex": Annotation(
        "gtex_file", None, "gtex", "GTEx v10 SuSiE eQTL", builds=("hg38",)
    ),
}


@dataclass(frozen=True)
class MissingReference:
    """Reference data the command needs that isn't installed."""

    id: str  # catalog code or annotation resource, e.g. "hs37d5", "clinvar"
    kind: str  # "genome", "annotation" or "tool" (`tools needs`)
    name: str  # e.g. "hs37d5", "ClinVar"
    reason: str
    # The `wgsextract` arguments that install it, or None when nothing can.
    install_arguments: list[str] | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "reason": self.reason,
            "installArguments": self.install_arguments,
        }


def missing_references(args: argparse.Namespace) -> list[MissingReference]:
    """What the parsed command line ``args`` needs and the library lacks."""
    command = str(getattr(args, "_command", "") or "")
    if command == "workflow run":
        args = _workflow_args_with_entry_inputs(args)
    needs = (
        optional_probe(genome_need, command, args),
        optional_probe(annotation_need, command, args),
    )
    missing = [need.missing for need in needs if need and need.missing]
    if command == "workflow run":
        missing.extend(_workflow_annotation_needs(args))
    if command == "annotate chain" and not getattr(args, "continue_on_error", False):
        names = {
            item.strip().lower()
            for item in (getattr(args, "annotations", "") or "").split(",")
        }
        for name in ("regulatory", "gtex"):
            if name in names:
                need = annotation_need(f"annotate {name}", args)
                if need and need.missing:
                    missing.append(need.missing)
    if ancestry := ancestry_reference_need(command, args):
        missing.append(ancestry)
    if pgs_need := pgs_reference_need(command, args):
        missing.append(pgs_need)
    missing.extend(yleaf_need(command, args))
    missing.extend(haplogrep_need(command, args))
    missing.extend(mitoleaf_need(command, args))
    if models := gene_models_need(command, args):
        missing.append(models)
    seen: set[tuple[str, str]] = set()
    unique: list[MissingReference] = []
    for item in missing:
        key = (item.kind, item.id)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _workflow_args_with_entry_inputs(args: argparse.Namespace) -> argparse.Namespace:
    """Resolve --entry alignment/VCFs onto a shallow copy of args for prerequisite checks."""
    entry_id = getattr(args, "entry", None)
    if not entry_id:
        return args
    try:
        from wgsextract_cli.core.mygenomes.library import resolve_entry_inputs

        alignment, vcfs = resolve_entry_inputs(str(entry_id))
    except Exception:
        return args
    if not alignment and not vcfs:
        return args
    ns = argparse.Namespace(**vars(args))
    if (
        not getattr(ns, "input", None) or getattr(ns, "input_from_config", False)
    ) and alignment:
        ns.input = alignment
    elif getattr(ns, "input_from_config", False):
        ns.input = None
    if not getattr(ns, "vcf_inputs", None) and vcfs:
        ns.vcf_inputs = tuple(vcfs)
    return ns


def _workflow_annotation_needs(args: argparse.Namespace) -> list[MissingReference]:
    """Missing annotation datasets that ``workflow run`` uses for VCF annotation."""
    has_vcfs = bool(getattr(args, "vcf_inputs", None))
    has_input = bool(getattr(args, "input", None))
    skip_calling = bool(getattr(args, "skip_calling", False))
    if not has_vcfs and (not has_input or skip_calling):
        return []
    from wgsextract_cli.core.vcf_input import vcf_workflow_annotations

    # Pick a representative input path so annotation_need can detect the sample's build.
    sample_args = argparse.Namespace(**vars(args))
    if not getattr(sample_args, "vcf_input", None):
        vcfs = getattr(args, "vcf_inputs", None) or ()
        sample_args.vcf_input = vcfs[0] if vcfs else getattr(args, "input", None)
    out: list[MissingReference] = []
    for ann in vcf_workflow_annotations("snp-indel"):
        cmd = f"annotate {ann}"
        if cmd not in ANNOTATION_COMMANDS:
            continue
        need = annotation_need(cmd, sample_args)
        if need and need.missing:
            out.append(need.missing)
    return out


@dataclass(frozen=True)
class GenomeNeed:
    """The reference genome a command line reads its BAM/CRAM or VCF
    with, and why (``reason``). ``fasta`` is the FASTA it would use: one the
    user named (``chosen``; theirs to vouch for, so not checked here), else
    one that fits the input, else the library's that doesn't (or None);
    ``missing`` is set when the library lacks a fitting one."""

    reason: str
    input: str
    fasta: str | None
    chosen: bool = False
    missing: MissingReference | None = None


@dataclass(frozen=True)
class AnnotationNeed:
    """The annotation data a VCF command line reads: ``path`` is the file it
    would use (named by its option, or installed), ``missing`` set when the
    library lacks it; ``fasta`` the reference the annotator normalises with
    (the VCF's ``build``'s), when the library has one."""

    annotation: Annotation
    vcf: str
    path: str | None
    missing: MissingReference | None = None
    fasta: str | None = None
    build: str | None = None


def _library_option(library: str | None) -> list[str]:
    """``--ref`` naming the library a command looks in, for its install. A
    library folder that doesn't exist yet is kept: the install creates it,
    and that is where the command will look."""
    if library and not is_fasta_path(library):
        return ["--ref", library]
    return []


def _explicit_library(ref: str | None) -> str | None:
    """The library folder an explicit ``--ref`` names (existing or not), or
    None for no ``--ref`` or a FASTA."""
    return ref if ref and not is_fasta_path(ref) else None


def _given_path(args: argparse.Namespace, dest: str) -> str | None:
    value = getattr(args, dest, None)
    return expand_path(value) if value else None


def _needs_genome(command: str, args: argparse.Namespace, input_path: str) -> str:
    """Why ``command`` needs the input's reference genome, or ''."""
    if command == "reads convert" and getattr(args, "to", None) == "cram":
        return command
    if command == "reads region":
        formats = str(getattr(args, "formats", "") or "").lower()
        if getattr(args, "ybrowse", False) or "fasta" in formats or "vcf" in formats:
            return "variant calling"
    if command in GENOME_COMMANDS:
        return "variant calling" if command == "call small" else command
    if input_path.lower().endswith(".cram") and command not in HEADER_ONLY_COMMANDS:
        return "reading the CRAM"
    return ""


def reads_vcf(command: str, args: argparse.Namespace) -> bool:
    """Whether ``command`` reads a VCF rather than its BAM/CRAM ``--input``:
    a VCF command (it has --vcf-input) that doesn't call variants."""
    return (
        hasattr(args, "vcf_input")
        and command not in GENOME_COMMANDS
        and command not in ALIGNMENT_AND_VCF_COMMANDS
    )


def selected_vcf(args: argparse.Namespace) -> str | None:
    """The VCF a VCF command reads, chosen as its handler chooses it
    (``vcf_input_handler``): --vcf-input or config default_input_vcf, or
    --input."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.vcf_input import select_vcf_input

    view = argparse.Namespace(**vars(args))
    explicit: set[str] = getattr(args, "_explicit_dests", set())
    if getattr(view, "vcf_input", None) is None and "vcf_input" not in explicit:
        view.vcf_input = settings.get("default_input_vcf")
    selected = select_vcf_input(view)
    return expand_path(selected) if selected else None


def _fits_bam(fasta: str, header: str) -> bool:
    """Whether every @SQ of a BAM header is in ``fasta`` with the same length
    (from its .fai; a FASTA without one is given the benefit of the doubt)."""
    from wgsextract_cli.core.ref_library.assets import header_sequences

    lengths = read_fai_lengths(fasta)
    if not lengths:
        return True
    return all(
        str(lengths.get(sq.get("SN", ""), "")) == sq.get("LN")
        for sq in header_sequences(header)
    )


def usable_fasta(fasta: str | None, input_path: str, header: str) -> bool:
    """Whether the command can use ``fasta`` with this input: decoding a CRAM
    takes the very sequences it was written against (names, lengths and the
    recorded M5 checksums); a BAM needs its contigs in the FASTA."""
    if not fasta or not Path(fasta).is_file():
        return False
    if input_path.lower().endswith(".cram"):
        from wgsextract_cli.core.alignment.metadata import cram_encoded_with

        return cram_encoded_with(fasta, input_path)
    return _fits_bam(fasta, header)


def genome_need(command: str, args: argparse.Namespace) -> GenomeNeed | None:
    """Resolve the command's input genome when needed and identifiable."""
    if command in VCF_GENOME_COMMANDS or (
        command == "qc vcf" and getattr(args, "engine", None) == "variantqc"
    ):
        return _vcf_genome_need(command, args)
    input_path = _given_path(args, "input")
    if (
        not input_path
        or not input_path.lower().endswith((".bam", ".cram"))
        or not Path(input_path).is_file()
        or command.split()[0] in {"ref", "data", "help", "tools", "serve"}
        or reads_vcf(command, args)
    ):
        return None
    reason = _needs_genome(command, args, input_path)
    if not reason:
        return None
    # realign and align name the target genome with --ref; the input's own
    # reference is --input-ref.
    realigns = hasattr(args, "input_ref")
    ref = _given_path(args, "input_ref" if realigns else "ref")
    if ref and is_fasta_path(ref):
        # A FASTA the user chose is theirs to vouch for; a missing one is the
        # command's own error, which nothing here installs.
        return GenomeNeed(reason, input_path, ref, chosen=True)
    library = _explicit_library(ref)

    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.ref_library.catalog import catalog_genome_for
    from wgsextract_cli.core.ref_library.models import identify_reference
    from wgsextract_cli.core.reference_resolver import ReferenceLibrary
    from wgsextract_cli.core.variant_files import calculate_bam_md5

    header = optional_probe(get_bam_header, input_path)
    if not header:
        return None  # The command itself reports an unreadable input.
    target = _given_path(args, "ref") if realigns else None
    if target and usable_fasta(target, input_path, header):
        # realign decodes with a --ref target that fits the input.
        return GenomeNeed(reason, input_path, target)
    signature = calculate_bam_md5(input_path, header=header)
    lib = ReferenceLibrary(
        library, signature, skip_full_search=True, input_path=input_path
    )
    if usable_fasta(lib.fasta, input_path, header):
        return GenomeNeed(reason, input_path, lib.fasta)
    genome = catalog_genome_for(header, signature)
    if genome:
        missing = MissingReference(
            id=str(genome["code"]),
            kind="genome",
            name=str(genome["code"]),
            reason=reason,
            install_arguments=[
                "ref",
                "get",
                str(genome["code"]),
                *_library_option(library),
            ],
        )
    else:
        model = identify_reference(header, signature)
        name = model.name if model else "matching"
        missing = MissingReference(
            id=name, kind="genome", name=name, reason=reason, install_arguments=None
        )
    return GenomeNeed(reason, input_path, lib.fasta, missing=missing)


_DEFAULT_VCF_CATALOG_CODES: dict[tuple[str, str], str] = {
    ("hg38", "Chr"): "hg38",
    ("hg38", "Num"): "hs38",
    ("hg19", "Num"): "hs37d5",
    ("hg19", "Chr"): "hg19",
    ("t2t", "Chr"): "T2Tv20",
    ("t2t", "Num"): "T2Tv20",
}


def _vcf_present_contigs(vcf_path: str) -> list[str]:
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.file_probes import ProbeError, checking
    from wgsextract_cli.core.utils import run_command

    tabix = get_tool_path("tabix")
    if tabix and any(Path(vcf_path + ext).is_file() for ext in (".tbi", ".csi")):
        try:
            with checking("indexed contigs", vcf_path):
                res = run_command([tabix, "-l", vcf_path], capture_output=True)
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]
        except ProbeError as error:
            error.warn()
    return []


def _fasta_build(installed: dict[str, int], fasta_path: str) -> str | None:
    from wgsextract_cli.core.builds import CHR1_LENGTH_BUILDS, build_from_path

    chr1 = next(
        (installed[name] for name in ("chr1", "1", "CHR1") if name in installed), None
    )
    if chr1 is not None and chr1 in CHR1_LENGTH_BUILDS:
        return CHR1_LENGTH_BUILDS[chr1]
    return build_from_path(Path(fasta_path).name)


def _compatible_vcf_fasta(
    directories: list[Path],
    header_lengths: dict[str, int],
    present_contigs: list[str],
    build: str | None,
    naming: str,
) -> str | None:
    from wgsextract_cli.core.ref_library.assets import reference_fasta_candidates

    candidates = [
        file
        for directory in directories
        for file in reference_fasta_candidates(directory)
    ]
    if header_lengths:
        for fasta in candidates:
            installed = read_fai_lengths(fasta)
            if (
                installed
                and all(name in installed for name in present_contigs)
                and all(
                    installed.get(name) == length
                    for name, length in header_lengths.items()
                )
            ):
                return fasta
    if not build:
        return None
    for fasta in candidates:
        installed = read_fai_lengths(fasta)
        if not installed or _fasta_build(installed, fasta) != build:
            continue
        if present_contigs:
            if not all(
                name in installed
                and (
                    name not in header_lengths
                    or installed[name] == header_lengths[name]
                )
                for name in present_contigs
            ):
                continue
        elif naming == "Chr" and not any(has_chr_prefix(k) for k in installed):
            continue
        elif naming == "Num" and "1" not in installed:
            continue
        return fasta
    return None


def _vcf_genome_need(command: str, args: argparse.Namespace) -> GenomeNeed | None:
    vcf = selected_vcf(args)
    if not vcf or not Path(vcf).is_file():
        return None
    ref = _given_path(args, "ref")
    if ref and is_fasta_path(ref):
        return GenomeNeed(command, vcf, ref, chosen=True)
    library = _explicit_library(ref)

    from wgsextract_cli.core import sample_workspace
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.builds import canonical_build
    from wgsextract_cli.core.ref_library.assets import reference_genomes_dir
    from wgsextract_cli.core.ref_library.catalog import (
        catalog_genome_for,
        get_available_genomes,
    )
    from wgsextract_cli.core.ref_library.models import sequence_lengths
    from wgsextract_cli.core.ref_library.resolver import library_roots
    from wgsextract_cli.core.vcf_reference import identify_vcf_reference

    root = library_roots(library).root
    header = optional_probe(get_bam_header, vcf) or ""

    header_lengths = sequence_lengths(header)
    present_contigs = _vcf_present_contigs(vcf)

    recorded_build: str | None = None
    ws = sample_workspace.workspace_for(vcf)
    if ws is not None:
        fact = ws.detected("build", vcf)
        if fact and isinstance(fact.value, str):
            recorded_build = canonical_build(fact.value)

    detection = identify_vcf_reference(
        vcf,
        ref_lib_dir=root,
        header=header,
        allow_body_sampling=recorded_build is None,
    )
    build = detection.build or recorded_build
    naming = detection.naming
    if not naming and present_contigs:
        naming = (
            "Chr"
            if any(has_chr_prefix(c, ignore_case=True) for c in present_contigs)
            else "Num"
        )

    directories = [Path(root), Path(reference_genomes_dir(root))] if root else []
    if directories:
        fasta = _compatible_vcf_fasta(
            directories, header_lengths, present_contigs, build, naming
        )
        if fasta:
            return GenomeNeed(command, vcf, fasta)

    genome = (
        catalog_genome_for(header, detection.signature) if detection.signature else None
    )
    if genome is None and build:
        fallback_code = _DEFAULT_VCF_CATALOG_CODES.get(
            (build, naming or "Chr")
        ) or _DEFAULT_VCF_CATALOG_CODES.get((build, "Chr"))
        if fallback_code:
            genome = next(
                (g for g in get_available_genomes() if g["code"] == fallback_code),
                None,
            )
    if genome:
        missing = MissingReference(
            id=str(genome["code"]),
            kind="genome",
            name=str(genome["code"]),
            reason=command,
            install_arguments=[
                "ref",
                "get",
                str(genome["code"]),
                *_library_option(library),
            ],
        )
    elif build:
        name = detection.major_build or build
        missing = MissingReference(
            id=name, kind="genome", name=name, reason=command, install_arguments=None
        )
    else:
        return None
    return GenomeNeed(command, vcf, None, missing=missing)


def annotation_need(command: str, args: argparse.Namespace) -> AnnotationNeed | None:
    """The annotation data the VCF command line ``args`` reads, or None when
    it reads none (or can't say: running the command explains why)."""
    annotation = ANNOTATION_COMMANDS.get(command)
    if not annotation:
        return None
    vcf = selected_vcf(args)
    if not vcf or not Path(vcf).is_file():
        return None
    from wgsextract_cli.core.builds import canonical_build
    from wgsextract_cli.core.reference_resolver import ReferenceLibrary

    ref = _given_path(args, "ref")
    if ref and is_fasta_path(ref) and not Path(ref).is_file():
        return None  # The command reports the missing FASTA itself.
    lib = ReferenceLibrary(ref, None, input_path=vcf)
    reported_build = lib.build
    tissue = getattr(args, "pairs", None) if annotation.resource == "gtex" else None
    resource_id, name = annotation.resource, annotation.name
    installed = (
        None
        if annotation.resource == "gtex"
        else getattr(lib, annotation.attribute, None)
    )
    if annotation.resource in {"regulatory", "gtex"}:
        from wgsextract_cli.core import gtex_data, regulatory_data, regulatory_overlap
        from wgsextract_cli.core.utils import UsageError
        from wgsextract_cli.core.vcf_build import require_grch38

        try:
            if annotation.resource == "gtex":
                require_grch38(vcf, "GTEx")
            else:
                regulatory_overlap.require_grch38(vcf)
        except UsageError:
            return None  # The command explains why the input build is unsafe.
        reported_build = "hg38"
        if (
            annotation.resource == "regulatory"
            and installed
            and not regulatory_data.provenance(Path(installed), verify=True)
        ):
            installed = None
        if annotation.resource == "gtex":
            table = gtex_data.path(lib.root, tissue)
            installed = (
                str(table)
                if gtex_data.installed(table, pairs=tissue, verify=True)
                else None
            )
            resource_id, name = gtex_data.resource(tissue), gtex_data.label(tissue)
    if annotation.option:
        if given := _given_path(args, annotation.option):
            return AnnotationNeed(
                annotation, vcf, given, fasta=lib.fasta, build=lib.build
            )
    if installed:
        return AnnotationNeed(
            annotation, vcf, str(installed), fasta=lib.fasta, build=reported_build
        )
    build = canonical_build(reported_build) if reported_build else None
    if build not in annotation.builds:
        return None  # The command explains the build it can't annotate.
    install = ["data", "get", annotation.resource, *_library_option(lib.root)]
    if annotation.per_build:
        install += ["--build", build]
    if tissue is not None:
        install += ["--pairs", tissue]
    return AnnotationNeed(
        annotation,
        vcf,
        None,
        fasta=lib.fasta,
        build=reported_build,
        missing=MissingReference(
            id=resource_id,
            kind="annotation",
            name=name,
            reason=command,
            install_arguments=install,
        ),
    )


def gene_models_need(command: str, args: argparse.Namespace) -> MissingReference | None:
    """The RefSeq transcript and exon models ``lookup gene`` reads for hg19/hg38,
    installed by ``wgsextract data get gene-map``, when the library lacks them."""
    if command != "lookup gene":
        return None
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.builds import build_from_chr1_length
    from wgsextract_cli.core.gene_models import transcripts_path
    from wgsextract_cli.core.gene_summary import TRANSCRIPT_BUILDS
    from wgsextract_cli.core.ref_library.models import sequence_lengths
    from wgsextract_cli.core.ref_library.resolver import library_roots

    inputs = [
        path
        for path in (_given_path(args, "input"), _given_path(args, "vcf_input"))
        if path
    ]
    builds: set[str | None] = set()
    for path in inputs:
        if not Path(path).is_file():
            return None  # The command itself reports a missing input.
        header = optional_probe(get_bam_header, path) or ""
        lengths = sequence_lengths(header) if header else {}
        if not lengths:
            return None
        builds.add(build_from_chr1_length(lengths))
    if len(builds) > 1 or None in builds:
        return None  # Mismatched or unknown input builds: let lookup gene explain.
    detected = next(iter(builds), None)
    requested = getattr(args, "build", None)
    if requested and detected and requested != detected:
        return None
    build = detected or requested or "hg38"
    if build not in TRANSCRIPT_BUILDS:
        return None
    explicit_lib = _explicit_library(_given_path(args, "ref"))
    root = library_roots(explicit_lib).root
    if transcripts_path(root, build) is not None:
        return None
    return MissingReference(
        id="gene-map",
        kind="annotation",
        name="Gene Maps",
        reason=command,
        install_arguments=["data", "get", "gene-map", *_library_option(explicit_lib)],
    )


def ancestry_reference_need(
    command: str, args: argparse.Namespace
) -> MissingReference | None:
    """The HGDP + 1KG reference ``ancestry admixture`` (Ancestral Roots) reads,
    installed by ``wgsextract data get ancestry``, when the library lacks
    it and the command line doesn't allow downloading it (``--download``)."""
    if command != "ancestry admixture" or getattr(args, "download", False):
        return None
    from wgsextract_cli.core import ancestry_reference

    ref = _given_path(args, "ref")
    reflib = ancestry_reference.library_for(ref)
    paint = getattr(args, "paint", None)
    input_path = _given_path(args, "input")
    is_chip_input = False
    if input_path:
        from wgsextract_cli.core.raw.reader import is_cfasta_path
        from wgsextract_cli.core.variant_files import is_vcf_path

        lower = input_path.lower()
        is_alignment = lower.endswith((".bam", ".cram", ".sam"))
        is_chip_input = (
            not is_alignment
            and not is_cfasta_path(input_path)
            and not is_vcf_path(input_path)
        )
    needs_painting = bool(paint) and (is_chip_input or not input_path)
    if ancestry_reference.installed(reflib) and (
        not needs_painting or ancestry_reference.painting_installed(reflib)
    ):
        return None
    return MissingReference(
        id="ancestry-reference",
        kind="annotation",
        name="Ancestral Roots Reference (HGDP + 1KG)",
        reason=command,
        install_arguments=[
            "data",
            "get",
            "ancestry",
            *_library_option(_explicit_library(ref)),
        ],
    )


def pgs_reference_need(
    command: str, args: argparse.Namespace
) -> MissingReference | None:
    """The PGS calibration reference and curated trait weights ``health pgs``
    reads, installed by ``wgsextract data get pgs``, when the library lacks
    them and ``--download`` is not set."""
    if command != "health pgs" or getattr(args, "download", False):
        return None
    if getattr(args, "scoring_file", None):
        return None
    from wgsextract_cli.core import pgs, pgs_reference

    trait = getattr(args, "trait", None)
    pgs_id = getattr(args, "pgs_id", None)
    is_curated = bool(trait) or (pgs_id in pgs.CURATED.values())
    if not is_curated:
        return None
    ref = _given_path(args, "ref")
    reflib = pgs_reference.library_for(ref)
    if pgs_reference.installed(reflib) and pgs_reference.curated_catalog_installed(
        reflib
    ):
        return None
    return MissingReference(
        id="pgs-reference",
        kind="annotation",
        name="Polygenic Score Reference & Curated Traits",
        reason=command,
        install_arguments=[
            "data",
            "get",
            "pgs",
            *_library_option(_explicit_library(ref)),
        ],
    )


def _files_cached(root: Path, files: dict[str, Any]) -> bool:
    from wgsextract_cli.core import read_scope

    for name, meta in files.items():
        path = root / name
        try:
            if (
                not read_scope.may_follow(path)
                or not path.is_file()
                or path.is_symlink()
                or path.stat().st_size != meta["size"]
            ):
                return False
        except OSError:
            return False
    return True


def _split_tree_ids(raw: object, default: str) -> list[str]:
    text = str(raw or default)
    ids = list(dict.fromkeys(part.strip() for part in text.split(",") if part.strip()))
    return ids or [default]


def yleaf_need(command: str, args: argparse.Namespace) -> list[MissingReference]:
    """The Yleaf prediction tables and tree data ``lineage y`` reads, installed
    by ``wgsextract data get yleaf``, when the library lacks them and
    ``--download`` is not set."""
    if (
        command not in ("lineage y", "workflow run")
        or (command == "workflow run" and not getattr(args, "input", None))
        or getattr(args, "download", False)
        or getattr(args, "tree_file", None)
    ):
        return []
    from wgsextract_cli.core.alignment.metadata import get_bam_header, get_vcf_build
    from wgsextract_cli.core.builds import (
        build_from_chr1_length,
        build_from_path,
        canonical_build,
    )
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.input_kinds import detect_input_kind
    from wgsextract_cli.core.microarray.revisions import file_declared_build
    from wgsextract_cli.core.ref_library.assets import (
        fasta_index_build,
        resolve_reference_library,
    )
    from wgsextract_cli.core.ref_library.models import sequence_lengths
    from wgsextract_cli.core.ref_library.resolver import library_roots
    from wgsextract_cli.core.variant_files import is_vcf_path
    from wgsextract_cli.ydna.yleaf_native import trees

    tree_ids = _split_tree_ids(
        getattr(args, "tree", None) or settings.get("y_tree"), trees.DEFAULT_TREE
    )
    if trees.DEFAULT_TREE in tree_ids and tree_ids[0] != trees.DEFAULT_TREE:
        tree_ids = [
            trees.DEFAULT_TREE,
            *[tid for tid in tree_ids if tid != trees.DEFAULT_TREE],
        ]
    ref = _given_path(args, "ref")
    explicit_lib = (library_roots(ref).root if ref else None) or _explicit_library(ref)
    library = Path(resolve_reference_library(explicit_lib))
    build = canonical_build(getattr(args, "build", None))
    if build not in trees.BUILDS:
        input_path = _given_path(args, "input")
        if input_path and Path(input_path).is_file():
            from wgsextract_cli.core.raw.reader import (
                ConsensusFastaReader,
                is_cfasta_path,
            )

            microarray = detect_input_kind(input_path) == "microarray"
            header = (
                ""
                if microarray or is_cfasta_path(input_path)
                else optional_probe(get_bam_header, input_path) or ""
            )
            lengths = sequence_lengths(header) if header else {}
            if lengths:
                build = canonical_build(build_from_chr1_length(lengths))
            if microarray:
                build = canonical_build(file_declared_build(Path(input_path)))
            if build not in trees.BUILDS and is_vcf_path(input_path):
                build = canonical_build(get_vcf_build(input_path, header=header))
            if build not in trees.BUILDS and is_cfasta_path(input_path):
                try:
                    with ConsensusFastaReader(input_path) as reader:
                        build = canonical_build(reader.build)
                except OSError:
                    pass
    if build not in trees.BUILDS and ref and is_fasta_path(ref):
        ref_path = Path(ref)
        if ref_path.is_file():
            build = canonical_build(
                fasta_index_build(ref_path) or build_from_path(ref_path.name)
            )
    if build not in trees.BUILDS:
        build = "hg38"
    primary_use_panel = getattr(args, "pos_file", None) is None
    lacking = [
        tree_id
        for idx, tree_id in enumerate(tree_ids)
        if tree_id in trees.MANIFEST["trees"]
        and not all(
            trees.asset_cached(asset)
            for asset in trees.tree_download_assets(
                tree_id, build, library, use_panel=(idx > 0 or primary_use_panel)
            )
        )
    ]
    if not lacking:
        return []
    # One Reference Data entry installs every tree, so one item covers them all.
    return [
        MissingReference(
            id="yleaf-tables",
            kind="annotation",
            name="Yleaf Y-DNA Trees & Tables",
            reason=command,
            install_arguments=[
                "data",
                "get",
                "yleaf",
                *_library_option(explicit_lib),
            ],
        )
    ]


def haplogrep_need(command: str, args: argparse.Namespace) -> list[MissingReference]:
    """The Haplogrep 3 mtDNA trees ``lineage mt`` reads, installed by
    ``wgsextract data get haplogrep``, when the library lacks them and
    ``--download`` is not set."""
    if (
        command not in ("lineage mt", "workflow run")
        or (command == "workflow run" and not getattr(args, "input", None))
        or getattr(args, "download", False)
        or getattr(args, "tree_file", None) is not None
    ):
        return []
    from wgsextract_cli.core import haplogrep_trees
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.ref_library.resolver import library_roots

    tree_ids = haplogrep_trees.selected_tree_ids(
        str(getattr(args, "tree", None) or settings.get("haplogrep_tree") or "")
    )
    ref = _given_path(args, "ref")
    explicit_lib = (library_roots(ref).root if ref else None) or _explicit_library(ref)
    library = haplogrep_trees.reference_library_for(Path(ref) if ref else None)
    lacking = [
        tree_id
        for tree_id in tree_ids
        if tree_id in haplogrep_trees.MANIFEST["trees"]
        and not _files_cached(
            haplogrep_trees.tree_location(tree_id, library).path.parent,
            haplogrep_trees.MANIFEST["trees"][tree_id]["files"],
        )
    ]
    if not lacking:
        return []
    return [
        MissingReference(
            id="haplogrep-trees",
            kind="annotation",
            name="Haplogrep Mito Trees",
            reason=command,
            install_arguments=[
                "data",
                "get",
                "haplogrep",
                *_library_option(explicit_lib),
            ],
        )
    ]


def mitoleaf_need(command: str, args: argparse.Namespace) -> list[MissingReference]:
    """The verified mitoLEAF table ``lineage mt --closest`` needs offline."""
    if (
        command != "lineage mt"
        or not getattr(args, "closest", None)
        or getattr(args, "download", False)
    ):
        return []
    from wgsextract_cli.core import mitoleaf
    from wgsextract_cli.core.ref_library.resolver import library_roots

    ref = _given_path(args, "ref")
    explicit_lib = (library_roots(ref).root if ref else None) or _explicit_library(ref)
    library = Path(explicit_lib) if explicit_lib else None
    if mitoleaf.verified(mitoleaf.table_path(library)):
        return []
    return [
        MissingReference(
            id="mitoleaf",
            kind="annotation",
            name="mitoLEAF Table S4",
            reason=command,
            install_arguments=[
                "data",
                "get",
                "mitoleaf",
                *_library_option(explicit_lib),
            ],
        )
    ]


def missing_reference_error(
    task: str,
    *,
    input_path: str | Path | None = None,
    header: str | None = None,
    signature: str | None = None,
    ref: str | Path | None = None,
    message: str | None = None,
) -> Any:
    """Build a ``CodedError('reference_missing', ...)`` naming the needed
    reference genome and how to install it whenever identifiable."""
    import os

    from wgsextract_cli.core.errors import ArtifactProblem, CodedError
    from wgsextract_cli.core.pixi_tools import _join_command

    artifact_source = (
        os.fspath(ref)
        if ref is not None
        else (os.fspath(input_path) if input_path is not None else "")
    )
    artifact = ArtifactProblem(artifact_source) if artifact_source else None
    if message:
        return CodedError("reference_missing", message, artifact=artifact)

    ref_text = os.fspath(ref) if ref is not None else None
    library_opt = _library_option(ref_text)
    input_text = os.fspath(input_path) if input_path is not None else None

    resolved_header = header or ""
    resolved_sig = signature
    if not resolved_header and input_text:
        low = input_text.lower()
        if low.endswith((".bam", ".cram")) and Path(input_text).is_file():
            try:
                from wgsextract_cli.core.alignment.metadata import get_bam_header

                resolved_header = optional_probe(get_bam_header, input_text) or ""
            except Exception:
                resolved_header = ""
    if resolved_header and not resolved_sig and input_text:
        try:
            from wgsextract_cli.core.variant_files import calculate_bam_md5

            resolved_sig = calculate_bam_md5(input_text, header=resolved_header)
        except Exception:
            resolved_sig = None

    genome: dict[str, Any] | None = None
    model_name: str | None = None
    if resolved_header:
        from wgsextract_cli.core.ref_library.catalog import catalog_genome_for
        from wgsextract_cli.core.ref_library.models import identify_reference

        genome = catalog_genome_for(resolved_header, resolved_sig or "")
        if not genome:
            model = identify_reference(resolved_header, resolved_sig or "")
            model_name = model.name if model else None

    install_cmd = (
        _join_command(["wgsextract", "ref", "get", str(genome["code"])])
        if genome
        else "wgsextract ref get <CODE>"
    )
    if library_opt:
        install_cmd += f" {_join_command(library_opt)}"
    list_cmd = _join_command(["wgsextract", "ref", "list", *library_opt])

    if (
        ref_text
        and is_fasta_path(ref_text)
        and not Path(expand_path(ref_text)).exists()
    ):
        if genome:
            advice = f"Install the matching genome with `{install_cmd}`."
        else:
            advice = (
                f"List available genomes with `{list_cmd}` and install one "
                f"with `{install_cmd}`."
            )
        text = (
            f"Reference FASTA not found: {ref_text}. Correct the --ref path. {advice}"
        )
    elif genome:
        code = str(genome["code"])
        text = (
            f"--ref is required for {task}: matching reference genome {code} is not "
            f"installed. Install it with `{install_cmd}`, or pass its FASTA with --ref."
        )
    elif model_name:
        text = (
            f"--ref is required for {task}: matching reference ({model_name}) is not "
            f"installed. List available genomes with `{list_cmd}`, install "
            f"with `{install_cmd}`, or pass its FASTA with --ref."
        )
    else:
        text = (
            f"--ref is required for {task}. List available genomes with "
            f"`{list_cmd}`, install with `{install_cmd}`, "
            "or pass a matching FASTA with --ref."
        )
    return CodedError("reference_missing", text, artifact=artifact)
