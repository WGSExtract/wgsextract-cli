"""``microarray merge``: merge 2-10 consumer microarray RAW files into a superkit."""

from __future__ import annotations

import tempfile
from collections.abc import Sequence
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
    MergedRow,
    VendorExportSummary,
    merge_raw_files,
)
from wgsextract_cli.core.microarray.raw_merge_render import (
    VENDOR_STYLE_ALIASES,
    VENDOR_STYLES,
    render_raw_merge_body_html,
    render_raw_merge_html,
    render_raw_merge_text,
    write_conflicts_tsv,
    write_merged_superkit,
    write_vendor_style_superkit,
)
from wgsextract_cli.core.microarray.raw_parse import build_key, raw_stem
from wgsextract_cli.core.microarray.templates import (
    _PACKAGED_TEMPLATES,
    _resolve_templates_roots,
    convert_to_vendor_format,
    format_provenance_line,
)
from wgsextract_cli.core.output_location import reports_dir_for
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


def _resolve_requested_formats(
    formats_arg: str | None,
) -> tuple[list[str], list[str]]:
    """Split ``--formats`` into ``(vendor_styles, template_formats)``."""
    if not formats_arg or not formats_arg.strip():
        return [], []
    styles: list[str] = []
    templates: list[str] = []
    for raw in formats_arg.split(","):
        token = raw.strip()
        if not token:
            continue
        style = VENDOR_STYLE_ALIASES.get(token.lower())
        if style is not None:
            if style not in styles:
                styles.append(style)
            continue
        name = resolve_format_key(token)
        if name is None or get_template_format(name) is None:
            raise UsageError(
                f"Format {token!r} is not a supported vendor style "
                "(23andme, ancestry, ftdna, myheritage) or chip template."
            )
        if name not in templates:
            templates.append(name)
    return styles, templates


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


def _matches_any_input(
    candidate: Path,
    input_paths: Sequence[Path],
    resolved_inputs: set[Path],
) -> bool:
    if candidate.resolve() in resolved_inputs:
        return True
    for inp in input_paths:
        try:
            if candidate.samefile(inp):
                return True
        except OSError:
            continue
    return False


def _ensure_no_input_overwrite(
    input_paths: list[Path],
    output_paths: list[Path],
    retire_paths: list[Path] | tuple[Path, ...] = (),
) -> None:
    resolved_inputs = {p.resolve() for p in input_paths}
    for out_path in output_paths:
        if _matches_any_input(out_path, input_paths, resolved_inputs):
            raise UsageError(
                f"Output path {out_path} would overwrite an input file; "
                "choose a different --output name or --outdir."
            )
    for retire_path in retire_paths:
        if _matches_any_input(retire_path, input_paths, resolved_inputs):
            raise UsageError(
                f"Stale output cleanup path {retire_path} matches an input file; "
                "choose a different --output name or --outdir."
            )


def _indel_calls_for_templates(
    merged_rows: Sequence[MergedRow],
) -> dict[tuple[str, str, str], str]:
    """Index merged InDel rows by ``(rsid, vendor_chrom, pos)`` for template export."""
    indel_calls: dict[tuple[str, str, str], str] = {}
    for row in merged_rows:
        if not row.is_indel:
            continue
        chroms = {row.chrom}
        if row.is_par:
            chroms.update({"25", "XY"})
        elif row.chrom == "X":
            chroms.add("23")
        elif row.chrom == "Y":
            chroms.add("24")
        elif row.chrom == "MT":
            chroms.update({"26", "M"})
        pos_str = str(row.pos)
        probe_ids = row.source_rsids or (row.rsid,)
        for pid in probe_ids:
            for chrom in chroms:
                indel_calls[(pid, chrom, pos_str)] = row.genotype
    return indel_calls


def run_microarray_merge(params: MicroarrayMergeParams) -> None:
    result = current_result()
    input_paths = [Path(p).expanduser().absolute() for p in params.inputs]
    verify_paths_exist({f"input #{i}": str(p) for i, p in enumerate(input_paths, 1)})
    for i, path in enumerate(input_paths, 1):
        result.add_input(path, f"raw_file_{i}")

    vendor_styles, template_formats = _resolve_requested_formats(params.formats)
    roots = _template_roots(str(params.ref) if params.ref else None)

    folder, stem, superkit_path = _resolve_output_targets(params, input_paths[0])
    report_dir = reports_dir_for(folder)
    report_dir.mkdir(parents=True, exist_ok=True)
    conflicts_path = report_dir / f"{stem}_conflicts.tsv"
    html_path = report_dir / f"{stem}_merge.html"

    # When only vendor styles are requested (and not the bare default or sole
    # 23andMe), write one union file per selected vendor style; otherwise write
    # <stem>.txt (using native 23andMe haploid encoding when 23andme is
    # explicitly selected, or the canonical 4-col writer for the bare default).
    explicit_23andme_default = vendor_styles == ["23andme"]
    write_default_superkit = not vendor_styles or explicit_23andme_default
    planned_style_paths: list[tuple[str, str, Path]] = []
    if not explicit_23andme_default:
        for style in vendor_styles:
            label, suffix = VENDOR_STYLES[style]
            planned_style_paths.append(
                (style, label, folder / f"{stem}_{label}{suffix}")
            )

    planned_template_paths: list[tuple[str, Path]] = []
    for fmt_name in template_formats:
        fmt_info = get_template_format(fmt_name)
        assert fmt_info is not None
        planned_template_paths.append(
            (fmt_name, folder / f"{stem}_{fmt_name}{fmt_info['suffix']}")
        )

    all_targets = [
        conflicts_path,
        *([superkit_path] if write_default_superkit else []),
        *([html_path] if params.html else []),
        *(p for _, _, p in planned_style_paths),
        *(p for _, p in planned_template_paths),
    ]
    kept_targets = {p.resolve() for p in all_targets}
    retire_paths: list[Path] = []
    if not params.html and html_path.resolve() not in kept_targets:
        retire_paths.append(html_path)
    if not write_default_superkit and superkit_path.resolve() not in kept_targets:
        retire_paths.append(superkit_path)
    for label, suffix in VENDOR_STYLES.values():
        candidate = folder / f"{stem}_{label}{suffix}"
        if candidate.resolve() not in kept_targets:
            retire_paths.append(candidate)
    for known_fmt, fmt_info in _TEMPLATE_FORMATS.items():
        candidate = folder / f"{stem}_{known_fmt}{fmt_info['suffix']}"
        if candidate.resolve() not in kept_targets:
            retire_paths.append(candidate)
    retire_paths = list(dict.fromkeys(retire_paths))
    _ensure_no_input_overwrite(input_paths, all_targets, retire_paths)

    summary, merged_rows = merge_raw_files(
        input_paths,
        conflict=params.conflict,
        template_roots=roots,
    )

    merged_bk = build_key(summary.build) or "hg19"
    for fmt_name in template_formats:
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

    with tempfile.TemporaryDirectory(dir=folder, prefix=".wgse_raw_merge_") as work:
        work_dir = Path(work)
        staged_map: dict[Path, Path] = {}

        if write_default_superkit:
            staged_superkit = work_dir / superkit_path.name
            if explicit_23andme_default:
                write_vendor_style_superkit(
                    staged_superkit,
                    "23andme",
                    summary,
                    merged_rows,
                    version=__version__,
                )
            else:
                write_merged_superkit(
                    staged_superkit, summary, merged_rows, version=__version__
                )
            staged_map[staged_superkit] = superkit_path

        for style, label, final_style in planned_style_paths:
            staged_style = work_dir / final_style.name
            auto_sites, auto_called = write_vendor_style_superkit(
                staged_style, style, summary, merged_rows, version=__version__
            )
            staged_map[staged_style] = final_style
            vendor_exports.append(
                VendorExportSummary(
                    format_name=label,
                    filename=final_style.name,
                    autosomal_sites=auto_sites,
                    autosomal_called=auto_called,
                )
            )

        if planned_template_paths:
            vendor_source = work_dir / f".{stem}_vendor_src.txt"
            write_merged_superkit(
                vendor_source,
                summary,
                merged_rows,
                version=__version__,
                include_indels=False,
            )
            indel_calls = _indel_calls_for_templates(merged_rows)
            merge_source = (
                "+".join(p.name for p in params.inputs[:3])
                if len(params.inputs) <= 3
                else f"{params.inputs[0].name} (+{len(params.inputs) - 1} files)"
            )
            merge_provenance = format_provenance_line(merge_source, version=__version__)
            for fmt_name, final_vendor in planned_template_paths:
                staged_vendor = work_dir / final_vendor.name
                tally = convert_to_vendor_format(
                    fmt_name,
                    str(vendor_source),
                    str(staged_vendor),
                    roots,
                    indel_calls=indel_calls,
                    quirks="corrected",
                    source_build=summary.build,
                    provenance_line=merge_provenance,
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

        primary_display = (
            superkit_path.name
            if write_default_superkit
            else planned_style_paths[0][2].name
        )
        summary = summary.with_output_files(
            output_file=primary_display,
            conflicts_file=conflicts_path.name,
            vendor_exports=vendor_exports,
        )

        if params.html:
            staged_html = work_dir / html_path.name
            staged_html.write_text(
                render_raw_merge_html(summary, version=__version__),
                encoding="utf-8",
                newline="\n",
            )
            staged_map[staged_html] = html_path

        # Always list conflicts_path last so publish_output_set acquires the same
        # lock key regardless of which --formats or --no-html flags are passed.
        staged_conflicts = work_dir / conflicts_path.name
        write_conflicts_tsv(staged_conflicts, summary)
        staged_map[staged_conflicts] = conflicts_path

        publish_output_set(staged_map, retire=tuple(retire_paths))

    result.set_manifest_stem(folder / f"{stem}_merge")
    if write_default_superkit:
        result.add_output(superkit_path, "raw_merge_superkit", kind="tsv")
    for style, _label, vpath in planned_style_paths:
        kind = "csv" if vpath.suffix.lower() == ".csv" else "tsv"
        result.add_output(vpath, f"raw_merge_{style}", kind=kind)
    for fmt_name, vpath in planned_template_paths:
        kind = "csv" if vpath.suffix.lower() == ".csv" else "tsv"
        result.add_output(vpath, f"raw_merge_{fmt_name.lower()}", kind=kind)
    result.add_output(conflicts_path, "raw_merge_conflicts", kind="tsv")
    if params.html:
        result.add_output(html_path, "raw_merge_html", kind="html")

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
