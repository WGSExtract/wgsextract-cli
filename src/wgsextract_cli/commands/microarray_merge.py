"""``microarray merge``: merge 2-10 consumer microarray RAW files into a superkit."""

from __future__ import annotations

import tempfile
from pathlib import Path

from wgsextract_cli import __version__
from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.microarray import MicroarrayMergeParams
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.microarray.formats import (
    _TEMPLATE_FORMATS,
    get_template_format,
    resolve_format_key,
)
from wgsextract_cli.core.microarray.raw_merge import (
    VendorExportSummary,
    merge_raw_files,
)
from wgsextract_cli.core.microarray.raw_merge_render import (
    render_raw_merge_body_html,
    render_raw_merge_html,
    render_raw_merge_text,
    write_conflicts_tsv,
    write_merged_superkit,
)
from wgsextract_cli.core.microarray.raw_parse import build_key, raw_stem
from wgsextract_cli.core.microarray.templates import (
    _PACKAGED_TEMPLATES,
    _resolve_templates_roots,
    convert_to_vendor_format,
)
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.result_card import set_card_html
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import verify_paths_exist


def _template_roots(ref: str | None) -> list[str]:
    ref_path = Path(ref).expanduser() if ref else None
    searches = [
        str(ref_path.parent if ref_path.is_file() else ref_path) if ref_path else None,
        resolve_reference_library(),
        str(_PACKAGED_TEMPLATES),
    ]
    roots: list[str] = []
    for base in searches:
        if not base:
            continue
        for root in _resolve_templates_roots(base):
            if root not in roots:
                roots.append(root)
    return roots


def _resolve_requested_formats(formats_arg: str | None) -> list[str]:
    if not formats_arg or not formats_arg.strip():
        return []
    resolved: list[str] = []
    for raw in formats_arg.split(","):
        token = raw.strip()
        if not token:
            continue
        name = resolve_format_key(token)
        if name is None or get_template_format(name) is None:
            raise UsageError(
                f"Format {token!r} is not a single vendor template; omit --formats "
                "for the superkit union alone, or pass vendor formats such as "
                "23andme_v3,23andme_v5,ancestry_v2,ftdna_v2,myheritage_v2."
            )
        if name not in resolved:
            resolved.append(name)
    return resolved


def _resolve_output_targets(
    params: MicroarrayMergeParams, first_input: Path
) -> tuple[Path, str, Path]:
    """Return ``(folder, stem, superkit_path)`` honoring ``--output`` and ``--outdir``."""
    default_folder = params.output_folder().expanduser().absolute()
    if params.output is not None:
        raw_out = params.output.strip()
        if not raw_out or raw_out.endswith(("/", "\\")):
            raise UsageError(
                f"--output must name a file, not a directory: {params.output!r}"
            )
        candidate = Path(raw_out).expanduser()
        if candidate.exists() and candidate.is_dir():
            raise UsageError(
                f"--output must name a file, not an existing directory: {params.output!r}"
            )
        if candidate.is_absolute() or candidate.parent != Path("."):
            folder = candidate.parent.absolute()
            name = candidate.name
        else:
            folder = default_folder
            name = candidate.name
        if name in {"", ".", ".."}:
            raise UsageError(f"Invalid --output file name: {params.output!r}")
        if not name.lower().endswith((".txt", ".tsv")):
            stem = name
            superkit_name = f"{name}.txt"
        else:
            stem = Path(name).stem
            superkit_name = name
        if not stem or stem in {".", ".."} or stem.startswith("."):
            raise UsageError(f"Invalid --output file stem: {params.output!r}")
    else:
        folder = default_folder
        stem = f"{raw_stem(first_input)}_merged"
        superkit_name = f"{stem}.txt"
    return folder, stem, folder / superkit_name


def _ensure_no_input_overwrite(
    input_paths: list[Path], output_paths: list[Path]
) -> None:
    resolved_inputs = {p.resolve() for p in input_paths}
    for out_path in output_paths:
        if out_path.resolve() in resolved_inputs:
            raise UsageError(
                f"Output path {out_path} would overwrite an input file; "
                "choose a different --output name or --outdir."
            )


def run_microarray_merge(params: MicroarrayMergeParams) -> None:
    result = current_result()
    input_paths = [Path(p).expanduser().absolute() for p in params.inputs]
    verify_paths_exist({f"input #{i}": str(p) for i, p in enumerate(input_paths, 1)})
    for i, path in enumerate(input_paths, 1):
        result.add_input(path, f"raw_file_{i}")

    vendor_formats = _resolve_requested_formats(params.formats)
    roots = _template_roots(str(params.ref) if params.ref else None)

    folder, stem, superkit_path = _resolve_output_targets(params, input_paths[0])
    conflicts_path = folder / f"{stem}_conflicts.tsv"
    html_path = folder / f"{stem}_merge.html"
    planned_vendor_paths: list[tuple[str, Path]] = []
    for fmt_name in vendor_formats:
        fmt_info = get_template_format(fmt_name)
        assert fmt_info is not None
        planned_vendor_paths.append(
            (fmt_name, folder / f"{stem}_{fmt_name}{fmt_info['suffix']}")
        )
    _ensure_no_input_overwrite(
        input_paths,
        [
            superkit_path,
            conflicts_path,
            *([] if not params.html else [html_path]),
            *(p for _, p in planned_vendor_paths),
        ],
    )

    summary, merged_rows = merge_raw_files(
        input_paths,
        conflict=params.conflict,
        template_roots=roots,
    )

    # Check template build compatibility before writing anything.
    merged_bk = build_key(summary.build) or "hg19"
    for fmt_name in vendor_formats:
        fmt_info = get_template_format(fmt_name)
        assert fmt_info is not None
        target_build = fmt_info.get("build") or "GRCh37"
        if (build_key(target_build) or "hg19") != merged_bk:
            raise WGSExtractError(
                f"Cannot export {fmt_name} ({target_build}) from a {summary.build} "
                "merged superkit; omit --formats or choose templates matching "
                f"{summary.build}."
            )

    folder.mkdir(parents=True, exist_ok=True)
    vendor_exports: list[VendorExportSummary] = []

    retire_paths: list[Path] = []
    if not params.html:
        retire_paths.append(html_path)
    selected_set = set(vendor_formats)
    for known_fmt, fmt_info in _TEMPLATE_FORMATS.items():
        if known_fmt in selected_set:
            continue
        stale_vendor = folder / f"{stem}_{known_fmt}{fmt_info['suffix']}"
        if stale_vendor.is_file():
            retire_paths.append(stale_vendor)

    with tempfile.TemporaryDirectory(dir=folder, prefix=".wgse_raw_merge_") as work:
        work_dir = Path(work)
        staged_superkit = work_dir / superkit_path.name
        write_merged_superkit(
            staged_superkit, summary, merged_rows, version=__version__
        )

        staged_map: dict[Path, Path] = {}
        if planned_vendor_paths:
            # Stage an SNV-preferred copy so InDel rows at shared coordinates
            # never overwrite SNV calls during coordinate-keyed template export.
            vendor_source = work_dir / f".{stem}_vendor_src.txt"
            write_merged_superkit(
                vendor_source,
                summary,
                merged_rows,
                version=__version__,
                prefer_snv_on_collision=True,
            )
            for fmt_name, final_vendor in planned_vendor_paths:
                staged_vendor = work_dir / final_vendor.name
                tally = convert_to_vendor_format(
                    fmt_name,
                    str(vendor_source),
                    str(staged_vendor),
                    roots,
                    quirks="corrected",
                    source_build=summary.build,
                )
                staged_map[staged_vendor] = final_vendor
                vendor_exports.append(
                    VendorExportSummary(
                        format_name=fmt_name,
                        filename=final_vendor.name,
                        autosomal_sites=tally.sites,
                        autosomal_called=tally.called,
                    )
                )

        summary = summary.with_output_files(
            output_file=superkit_path.name,
            conflicts_file=conflicts_path.name,
            vendor_exports=vendor_exports,
        )

        staged_conflicts = work_dir / conflicts_path.name
        write_conflicts_tsv(staged_conflicts, summary)
        staged_map[staged_conflicts] = conflicts_path

        if params.html:
            staged_html = work_dir / html_path.name
            staged_html.write_text(
                render_raw_merge_html(summary, version=__version__),
                encoding="utf-8",
                newline="\n",
            )
            staged_map[staged_html] = html_path

        # List the always-written merged superkit last so publish_output_set
        # always acquires the same primary lock under both --html and --no-html.
        staged_map[staged_superkit] = superkit_path
        publish_output_set(staged_map, retire=tuple(retire_paths))

    result.set_manifest_stem(folder / f"{stem}_merge")
    result.add_output(superkit_path, "raw_merge_superkit", kind="tsv")
    result.add_output(conflicts_path, "raw_merge_conflicts", kind="tsv")
    if params.html:
        result.add_output(html_path, "raw_merge_html", kind="html")
    for fmt_name, vpath in planned_vendor_paths:
        kind = "csv" if vpath.suffix.lower() == ".csv" else "tsv"
        result.add_output(vpath, f"raw_merge_{fmt_name.lower()}", kind=kind)

    if summary.karyotype_mismatch:
        karyotype_list = ", ".join(
            f"{item.filename}: {item.karyotype}"
            for item in summary.inputs
            if item.karyotype
        )
        result.warn(
            "raw_merge_sex_mismatch",
            f"Inferred biological sex differs across input files ({karyotype_list}); "
            "non-PAR X markers were merged as diploid.",
        )

    result.set_details(summary.to_dict())
    result.add_metrics(
        input_files=len(summary.inputs),
        total_snps=summary.total_snps,
        called_snps=summary.called_snps,
        nocall_snps=summary.nocall_snps,
        single_file_called=summary.single_file_called,
        multi_file_agreed=summary.multi_file_agreed,
        conflicts=summary.conflicts,
        conflicts_resolved_called=summary.conflicts_resolved_called,
        strand_normalized=summary.strand_normalized,
        conflict_policy=summary.conflict_policy,
        par_reconciled=summary.par_reconciled,
        vendor_exports=len(summary.vendor_exports),
    )
    set_card_html(result, render_raw_merge_body_html(summary))
    human_output(render_raw_merge_text(summary))


run = cli_handler(MicroarrayMergeParams, run_microarray_merge)
