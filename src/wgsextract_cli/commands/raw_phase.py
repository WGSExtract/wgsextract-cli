"""``raw phase``: Mendelian trio/duo phasing of a ``.dfna`` into maternal and paternal haploid FASTAs."""

from __future__ import annotations

import logging

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.raw import RawPhaseParams
from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.raw.dfasta_phase import phase_dfasta_trio
from wgsextract_cli.core.raw.dfasta_phase_render import (
    render_phase_html,
    render_phase_text,
    render_phase_tsv,
)
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import get_resource_threads
from wgsextract_cli.core.variant_files import verify_paths_exist


def run_raw_phase(params: RawPhaseParams) -> None:
    """Execute ``wgsextract raw phase``."""
    proband_path = params.input.expanduser().absolute()
    mother_path = params.mother.expanduser().absolute() if params.mother else None
    father_path = params.father.expanduser().absolute() if params.father else None

    check_paths: dict[str, str] = {"--input": str(proband_path)}
    if mother_path is not None:
        check_paths["--mother"] = str(mother_path)
    if father_path is not None:
        check_paths["--father"] = str(father_path)
    verify_paths_exist(check_paths)

    tools = ["samtools"] + (["bgzip"] if params.compress else [])
    verify_dependencies(tools)
    log_dependency_info(tools)

    folder = (
        params.outdir.expanduser().absolute()
        if params.outdir is not None
        else proband_path.parent
    )
    folder.mkdir(parents=True, exist_ok=True)

    stem = input_stem(proband_path)
    ext = ".hfna.gz" if params.compress else ".hfna"
    mat_out = folder / f"{stem}_maternal{ext}"
    pat_out = folder / f"{stem}_paternal{ext}"
    tsv_out = folder / f"{stem}_phase.tsv"
    html_out = folder / f"{stem}_phase.html"
    threads = get_resource_threads(params.threads)

    logging.info(
        "Phasing %s into %s and %s...", proband_path.name, mat_out.name, pat_out.name
    )
    phase_res = phase_dfasta_trio(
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
    result.add_output(mat_out, "maternal_hfna")
    result.add_output(pat_out, "paternal_hfna")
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


cmd_phase = cli_handler(RawPhaseParams, run_raw_phase)
