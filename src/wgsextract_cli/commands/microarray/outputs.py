"""Convert the combined microarray calls into vendor and AADR formats."""

import functools
import logging
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from pyliftover import LiftOver

from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
from wgsextract_cli.commands.microarray.combined import (
    record_aadr,
    record_kept,
    record_kit,
    record_liftover,
    zip_aadr,
    zip_kit,
)
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.aadr_resources import resolve_aadr_resource_root
from wgsextract_cli.core.builds import is_hg38_build, is_t2t_build
from wgsextract_cli.core.command_messages.microarray import LOG_MESSAGES
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.liftover_chains import MISSING_CHAIN_HINT
from wgsextract_cli.core.microarray.aadr import (
    aadr_panel,
    aadr_vcf_nocalls,
    write_aadr_outputs,
)
from wgsextract_cli.core.microarray.formats import (
    COMBINED_V3_FORMAT,
    resolve_format_key,
)
from wgsextract_cli.core.microarray.identity import identity_policy
from wgsextract_cli.core.microarray.indels import IndelCalls
from wgsextract_cli.core.microarray.quirks import quirks_mode
from wgsextract_cli.core.microarray.targets import (
    lifted_chain,
)
from wgsextract_cli.core.microarray.templates import (
    GenotypeTally,
    _resolve_templates_roots,
)
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.resolver import LibraryRoots
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.table_writer import Column, write_table
from wgsextract_cli.core.utils import UsageError, WGSExtractError

PACKAGED_ASSETS = absolute_path(__file__).parents[2] / "assets"


def target_root(roots: LibraryRoots) -> str | None:
    """Where the genome-wide target is built: beside a FASTA kept outside the
    library when chip templates are found from there (the target is built from
    those), else in the library."""
    if roots.beside_fasta and roots.root and read_scope.may_follow(roots.beside_fasta):
        library = absolute_path(roots.root)
        if any(
            read_scope.may_follow(t) and not absolute_path(t).is_relative_to(library)
            for t in _resolve_templates_roots(roots.beside_fasta)
        ):
            return roots.beside_fasta
    return roots.root


def template_search_roots(
    ref_fasta: str | None,
    lib_root: str | None,
    *,
    scoped: bool = False,
) -> list[str]:
    roots: list[str] = []
    # Templates ship with the reference library (`data get bootstrap`); search it too
    # when --ref is a FASTA kept elsewhere. Last, the few the CLI ships itself.
    candidates = (
        str(Path(ref_fasta).parent) if ref_fasta else None,
        lib_root,
        resolve_reference_library(),
    )
    for root in candidates:
        if (
            root
            and root not in roots
            and (not scoped or read_scope.may_follow(Path(root)))
        ):
            roots.append(root)
    packaged = str(PACKAGED_ASSETS)
    if packaged not in roots:
        roots.append(packaged)
    return roots


def _template_search_roots(ref_fasta: str, lib: ReferenceLibrary) -> list[str]:
    return template_search_roots(ref_fasta, lib.root)


def _liftover_chain_for(lib: ReferenceLibrary) -> str | None:
    """Return the GRCh38->GRCh37 chain when GRCh38 calls are projected onto the
    templates' GRCh37 markers."""
    if lib.build and is_t2t_build(lib.build):
        raise WGSExtractError(
            "Microarray formats use hg19 coordinates; T2T input is not supported."
        )
    if not (lib.build and is_hg38_build(lib.build)):
        return None
    if lib.liftover_chain:
        return lib.liftover_chain
    raise UsageError(
        "GRCh38 input needs the GRCh38_to_GRCh37.chain.gz liftOver chain for "
        f"microarray formats, but it isn't in {lib.searched_description()} (or "
        f"their downloads/, ref/ and microarray/ subdirectories). {MISSING_CHAIN_HINT}"
    )


def _convert_microarray_outputs(
    *,
    params: MicroarrayMakeParams,
    outdir: str,
    base_name: str,
    lib: ReferenceLibrary,
    combined_kit_txt: str,
    ref_fasta: str,
    start_total: float,
    aadr_vcf: str | None = None,
    aadr_workdir: str | None = None,
    aadr_liftover: LiftOver | None = None,
    indel_calls: IndelCalls | None = None,
    legacy_combined_kit_txt: str | None = None,
    formats: list[str] | None = None,
    provenance_line: str | None = None,
    resolve_template_roots: Callable[
        [str, ReferenceLibrary], list[str]
    ] = _template_search_roots,
) -> dict[str, GenotypeTally]:
    """Write the requested outputs (``formats``, default all of
    ``params.formats``); return each vendor file's autosomal tally."""
    from wgsextract_cli.core.microarray.combined_v3 import convert_to_combined_v3
    from wgsextract_cli.core.microarray.templates import (
        convert_to_vendor_format,
        get_template_format,
        liftover_hg38_to_hg19,
    )

    identity = identity_policy(params)
    quirks = quirks_mode(params)
    converter: Callable[..., GenotypeTally] = convert_to_vendor_format
    if identity.resolve_rsids:
        converter = functools.partial(converter, identity=identity)
    if quirks != "corrected":
        converter = functools.partial(converter, quirks=quirks)
    if provenance_line:
        converter = functools.partial(converter, provenance_line=provenance_line)

    template_search_roots = resolve_template_roots(ref_fasta, lib)
    liftover: dict[str, int] = {}
    requested_formats = params.formats.split(",") if formats is None else formats

    # 3. Liftover if needed (vendor templates use hg19 coordinates)
    final_txt = legacy_combined_kit_txt or combined_kit_txt
    chain = (
        _liftover_chain_for(lib)
        if any(aadr_panel(key) is None for key in requested_formats)
        else None
    )
    if chain:
        combined_path = Path(final_txt)
        hg19_txt = str(combined_path.with_name(combined_path.stem + "_hg19.txt"))
        logging.info(LOG_MESSAGES["micro_liftover_warn"])
        start_lift = time.time()
        try:
            lifted = liftover_hg38_to_hg19(
                final_txt,
                hg19_txt,
                chain,
                templates_dir=template_search_roots,
                reflib_dir=(
                    resolve_reference_library()
                    if settings.get("reference_library")
                    else None
                ),
            )
        except (OSError, ValueError) as e:
            raise WGSExtractError(f"Microarray liftover failed: {e}") from e
        # Kept on the outputs too, so a run that reuses them reports them.
        liftover = {f"liftover_{key}": n for key, n in lifted._asdict().items()}
        record_liftover(liftover)
        final_txt = hg19_txt
        record_kept(hg19_txt, outdir, "combined_kit_hg19", liftover)
        logging.info(f"Liftover took {time.time() - start_lift:.2f}s")

    # 4. Convert to vendor formats
    start_fmt = time.time()
    tallies: dict[str, GenotypeTally] = {}
    vcf_nocalls = None
    written_panels: set[str] = set()
    for fmt_key in requested_formats:
        panel = aadr_panel(fmt_key)
        if panel:
            if panel in written_panels:
                continue
            output_prefix = str(Path(outdir, f"{base_name}_AADR_{panel}"))
            try:
                if not written_panels and aadr_vcf:
                    vcf_nocalls = aadr_vcf_nocalls(aadr_vcf, aadr_workdir or outdir)
                write_aadr_outputs(
                    panel,
                    (
                        combined_kit_txt
                        if panel == "2m"
                        else legacy_combined_kit_txt or combined_kit_txt
                    ),
                    output_prefix,
                    sample_id=params.aadr_sample_id,
                    sex=params.aadr_sex,
                    lifter=aadr_liftover,
                    vcf_nocalls=vcf_nocalls,
                    reflib_dir=resolve_aadr_resource_root(lib, panel),
                    provenance_line=provenance_line,
                )
            except (
                OSError,
                ValueError,
                subprocess.SubprocessError,
                WGSExtractError,
            ) as e:
                raise WGSExtractError(f"Failed to generate AADR {panel}: {e}") from e
            try:
                zip_aadr(output_prefix)
            except OSError as e:
                raise WGSExtractError(f"Failed to zip AADR {panel}: {e}") from e
            record_aadr(outdir, base_name, panel)
            written_panels.add(panel)
            continue
        real_fmt = resolve_format_key(fmt_key)
        if real_fmt is None:
            continue

        logging.info(LOG_MESSAGES["micro_generating_fmt"].format(format=real_fmt))

        fmt_info = get_template_format(real_fmt)
        suffix = fmt_info["suffix"] if fmt_info else ".txt"
        output_file = str(Path(outdir, f"{base_name}_{real_fmt}{suffix}"))
        try:
            if real_fmt == COMBINED_V3_FORMAT:
                hg18_chain = lifted_chain(lib.root, "NCBI36", lib.resource_roots)
                tallies[real_fmt] = convert_to_combined_v3(
                    final_txt,
                    output_file,
                    template_search_roots,
                    hg18_chain,
                    identity=identity,
                )
            else:
                lift_chain = (
                    lifted_chain(lib.root, fmt_info["build"], lib.resource_roots)
                    if fmt_info and fmt_info.get("build") and lib.root
                    else None
                )
                format_converter = (
                    functools.partial(converter, indel_calls=indel_calls[real_fmt])
                    if indel_calls is not None and real_fmt in indel_calls
                    else converter
                )
                tallies[real_fmt] = format_converter(
                    real_fmt, final_txt, output_file, template_search_roots, lift_chain
                )
        except (OSError, ValueError, WGSExtractError) as e:
            raise WGSExtractError(f"Failed to generate {real_fmt}: {e}") from e
        try:
            output_file = zip_kit(output_file)
        except OSError as e:
            raise WGSExtractError(f"Failed to zip {real_fmt}: {e}") from e
        record_kit(output_file, real_fmt, tallies[real_fmt], liftover)
        logging.info(f"Generated {output_file}")
    fmt_duration = time.time() - start_fmt
    logging.info(f"Format conversion (all) took {fmt_duration:.2f}s")

    total_duration = time.time() - start_total
    logging.info(f"Total microarray process took {total_duration:.2f}s")
    return tallies


GENOTYPE_TABLE = (
    Column("rsid", "TEXT", "Target ID: an rsID or a vendor probe ID."),
    Column("chrom", "TEXT", "Chromosome, as in the input."),
    Column(
        "pos",
        "INTEGER",
        "1-based position in the input's build (GRCh37 for CHM13 inputs).",
    ),
    Column("genotype", "TEXT", "Called alleles, e.g. AG; -- is a no-call."),
)


def _export_genotypes(
    combined_kit_txt: str, path: str, table_format: str, metadata: dict[str, str]
) -> None:
    """Save the combined kit's genotypes (every target, before liftover and
    vendor formatting) as a typed table."""

    def rows() -> Iterator[tuple[str, str, int, str]]:
        with open(combined_kit_txt, encoding="utf-8") as kit:
            for line in kit:
                if line.startswith("#") or not line.strip():
                    continue
                rsid, chrom, pos, genotype = line.rstrip("\n").split("\t")[:4]
                yield rsid, chrom, int(pos), genotype

    count = write_table(path, GENOTYPE_TABLE, rows(), table_format, metadata=metadata)
    current_result().add_output(path, "genotype_table", metrics={"rows": count})
    logging.info(f"Genotype table saved to {path}")
