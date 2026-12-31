"""``consensus phase``: Mendelian trio/duo phasing of a ``.cfa`` into maternal and paternal haploid FASTAs."""

from __future__ import annotations

import logging
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.consensus import ConsensusPhaseParams
from wgsextract_cli.commands.consensus.hfasta import (
    _paths_collide,
    _reject_output_input_collisions,
)
from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.microarray.raw_parse import raw_stem
from wgsextract_cli.core.output_location import reports_dir_for
from wgsextract_cli.core.raw.cfasta_phase import phase_cfasta_trio
from wgsextract_cli.core.raw.cfasta_phase_render import (
    render_phase_html,
    render_phase_text,
    render_phase_tsv,
)
from wgsextract_cli.core.raw.microarray_phase import (
    microarray_output_suffix,
    phase_microarray_trio,
)
from wgsextract_cli.core.raw.reader import is_cfasta_path, is_hfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import WGSExtractError, get_resource_threads
from wgsextract_cli.core.variant_files import verify_paths_exist


def _protected_phase_inputs(
    proband: Path, mother: Path | None, father: Path | None
) -> list[tuple[str, Path]]:
    assets: list[tuple[str, Path]] = []
    for label, path in (
        ("proband input", proband),
        ("mother input", mother),
        ("father input", father),
    ):
        if path is None:
            continue
        assets.append((label, path))
        for suffix in (".fai", ".gzi"):
            assets.append((f"{label} {suffix} index", Path(f"{path}{suffix}")))
    return assets


def run_raw_phase(params: ConsensusPhaseParams) -> None:
    """Execute ``wgsextract consensus phase``."""
    proband_path = params.input.expanduser().absolute()
    mother_path = params.mother.expanduser().absolute() if params.mother else None
    father_path = params.father.expanduser().absolute() if params.father else None

    check_paths: dict[str, str] = {"--input": str(proband_path)}
    if mother_path is not None:
        check_paths["--mother"] = str(mother_path)
    if father_path is not None:
        check_paths["--father"] = str(father_path)
    verify_paths_exist(check_paths)

    is_cfasta = is_cfasta_path(proband_path) or is_hfasta_path(proband_path)

    folder = params.output_folder().expanduser().absolute()
    folder.mkdir(parents=True, exist_ok=True)

    if is_cfasta:
        tools = ["samtools"] + (["bgzip"] if params.compress else [])
        verify_dependencies(tools)
        log_dependency_info(tools)
        stem = input_stem(proband_path)
        ext = ".cfa.gz" if params.compress else ".cfa"
    else:
        stem = raw_stem(proband_path)
        ext = microarray_output_suffix(proband_path)

    report_dir = reports_dir_for(folder)
    report_dir.mkdir(parents=True, exist_ok=True)
    mat_out = folder / f"{stem}_maternal{ext}"
    pat_out = folder / f"{stem}_paternal{ext}"
    tsv_out = report_dir / f"{stem}_phase.tsv"
    html_out = report_dir / f"{stem}_phase.html"
    protected = _protected_phase_inputs(proband_path, mother_path, father_path)
    for out_file in (mat_out, pat_out):
        _reject_output_input_collisions(
            out_file, compress=is_cfasta and params.compress, protected=protected
        )
    for report_out in (tsv_out, html_out):
        for label, src in protected:
            if _paths_collide(report_out, src):
                raise WGSExtractError(
                    f"Output {report_out} would overwrite {label} ({src})."
                )

    logging.info(
        "Phasing %s into %s and %s...", proband_path.name, mat_out.name, pat_out.name
    )
    if is_cfasta:
        threads = get_resource_threads(params.threads)
        phase_res = phase_cfasta_trio(
            proband_path,
            mother_path=mother_path,
            father_path=father_path,
            maternal_out=mat_out,
            paternal_out=pat_out,
            region=params.region,
            unphased=params.unphased,
            compress=params.compress,
            threads=threads,
        )
    else:
        phase_res = phase_microarray_trio(
            proband_path,
            mother_path=mother_path,
            father_path=father_path,
            maternal_out=mat_out,
            paternal_out=pat_out,
            region=params.region,
            unphased=params.unphased,
        )

    with (
        safe_output(str(tsv_out)) as staged,
        open(staged, "w", encoding="utf-8", newline="\n") as fh,
    ):
        fh.write(render_phase_tsv(phase_res))

    result = current_result()
    result.set_manifest_stem(folder / f"{stem}_phase")
    result.add_input(proband_path, "proband")
    if mother_path is not None:
        result.add_input(mother_path, "mother")
    if father_path is not None:
        result.add_input(father_path, "father")
    result.add_output(mat_out, "maternal_hfna" if is_cfasta else "maternal_microarray")
    result.add_output(pat_out, "paternal_hfna" if is_cfasta else "paternal_microarray")
    result.add_output(tsv_out, "phase_tsv", kind="tsv")

    if params.html:
        with (
            safe_output(str(html_out)) as staged,
            open(staged, "w", encoding="utf-8", newline="\n") as fh,
        ):
            fh.write(render_phase_html(phase_res))
        result.add_output(html_out, "phase_html", kind="html")

    t = phase_res.totals
    result.set_details(phase_res.to_dict())
    result.add_metrics(
        contigs_phased=len(phase_res.contigs),
        het_total=t.het_total,
        het_phased=t.het_phased,
        het_unphased=t.het_unphased,
        phase_rate=round(t.phase_rate, 6) if t.phase_rate is not None else None,
        mendelian_violations=t.mendelian_violations,
        ins_phased=t.ins_phased,
        ins_unphased=t.ins_unphased,
    )
    human_output(render_phase_text(phase_res))


cmd_phase = cli_handler(ConsensusPhaseParams, run_raw_phase)
