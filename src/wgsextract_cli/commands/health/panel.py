"""``health panel bed``: genes, presets and research panels to BED."""

import hashlib
import logging
from pathlib import Path

from wgsextract_cli.api._specs.health import HealthPanelBedParams
from wgsextract_cli.core import panel
from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.file_probes import optional_probe
from wgsextract_cli.core.panel_presets import PRESETS, preset_genes
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.ref_library.mitochondrial import (
    RCRS_MD5,
    fasta_mito,
    sequence_md5,
)
from wgsextract_cli.core.results import Scalar, current_result, human_output, warn
from wgsextract_cli.core.utils import UsageError


def _list_presets() -> None:
    listing = []
    for preset in PRESETS.values():
        genes = list(preset_genes(preset))
        genes += [f"{s.name} ({s.first}..{s.last})" for s in preset.spans]
        listing.append(
            {
                "name": preset.name,
                "title": preset.title,
                "source": preset.source,
                "note": preset.note,
                "loci": genes,
            }
        )
        count = f"{len(genes)} {'locus' if len(genes) == 1 else 'loci'}"
        human_output(f"{preset.name}: {preset.title}, {count}")
        human_output(f"  Source: {preset.source}")
        if preset.note:
            human_output(f"  {preset.note}")
        human_output(f"  {', '.join(genes)}")
    current_result().set_details({"presets": listing})


def _genes_label(loci: list[panel.Locus]) -> list[str]:
    """Up to three gene symbols, else a digest of them, so that panels of
    different genes get different file names."""
    symbols = sorted({x.symbol for x in loci})
    if not symbols:
        return []
    if len(symbols) <= 3:
        return ["-".join(symbols)]
    digest = hashlib.sha256(",".join(symbols).encode()).hexdigest()[:8]
    return [f"{len(symbols)}genes-{digest}"]


def _reference(params: HealthPanelBedParams) -> tuple[dict[str, int], str | None]:
    """The --ref FASTA's contig lengths and build (none for a library folder)."""
    if params.ref is None:
        return {}, None
    ref = Path(params.ref).expanduser()
    if ref.is_dir():
        logging.info(
            "--ref %s is a folder; writing chrN names. Give the FASTA MinKNOW "
            "uses to match its contig names.",
            ref,
        )
        return {}, None
    lengths = read_fai_lengths(ref)
    if not lengths:
        raise UsageError(
            f"--ref {ref} has no readable .fai index; make one with "
            f"'samtools faidx {ref}'."
        )
    return lengths, build_from_chr1_length(lengths)


def _panel_genes(
    params: HealthPanelBedParams, build: str | None
) -> tuple[panel.Annotations, list[str]]:
    if params.panel is None:
        return panel.load_annotations(build or "hg38"), []
    from wgsextract_cli.commands.health._panel_check import inspect_panel
    from wgsextract_cli.core.panel_spec import PANEL_BUILDS

    document, notes, details = inspect_panel(params.panel, build)
    declared = document.get("build")
    if (
        params.control_pool is not None
        and declared is not None
        and PANEL_BUILDS[declared] != notes.build
    ):
        raise UsageError(
            f"--control-pool requires the panel's {declared} build, not {notes.build}."
        )
    records = [gene for group in details["groups"] for gene in group["genes"]]
    records += [haplotype["gene"] for haplotype in details["haplotypes"]]
    return notes, [gene["symbol"] for gene in records if "symbol" in gene]


def _resolve_loci(
    params: HealthPanelBedParams, notes: panel.Annotations, names: list[str]
) -> tuple[list[panel.Locus], list[str]]:
    loci: list[panel.Locus] = []
    for name in params.presets:
        if params.no_merge and PRESETS[name].spans:
            raise UsageError(
                f"--preset {name} includes a multi-gene region; give individual "
                "genes with --no-merge."
            )
        loci += panel.preset_loci(name, notes)
    names += panel.split_gene_names(params.genes)
    if params.gene_file:
        gene_file = Path(params.gene_file).expanduser()
        current_result().add_input(gene_file, "gene_file")
        names += panel.read_gene_file(gene_file)
    resolved = panel.resolve_genes(names, notes)
    loci += resolved.loci
    for given, symbol in resolved.aliases.items():
        warn(
            "gene_alias",
            f"{given} is an alias of {symbol}; targeting {symbol}.",
            gene=given,
            symbol=symbol,
        )
    if not loci:
        raise UsageError("No genes to target.")
    return loci, [*dict.fromkeys(params.presets), *_genes_label(resolved.loci)]


def _match_reference(
    loci: list[panel.Locus],
    notes: panel.Annotations,
    fai: dict[str, int],
    exact: bool,
    ref: Path | None,
) -> tuple[list[panel.Locus], dict[str, int], dict[str, str]]:
    lengths = dict(notes.contigs)
    contig_names = {c: c for c in lengths}
    differ: list[str] = []
    if fai:
        contig_names, differ = panel.reference_contigs(fai, notes)
        wrong = [c for c in differ if c != "chrM"]
        if wrong:
            raise UsageError(
                f"--ref doesn't match {notes.build}: {', '.join(wrong)} "
                f"{'has' if len(wrong) == 1 else 'have'} other lengths."
            )
        missing = sorted({x.symbol for x in loci if x.chrom not in contig_names})
        if missing:
            if exact:
                raise UsageError(f"--ref lacks the contigs of {', '.join(missing)}.")
            warn(
                "panel_contig_missing",
                f"--ref lacks the contigs of {', '.join(missing)}; left out.",
                genes=",".join(missing),
            )
            loci = [x for x in loci if x.chrom in contig_names]
            if not loci:
                raise UsageError("--ref has none of the targeted contigs.")
    if any(x.chrom == "chrM" for x in loci):
        name = contig_names["chrM"]
        non_rcrs = "chrM" in differ
        if notes.build == "t2t" and not non_rcrs:
            # The T2T annotation uses rCRS positions. Original CHM13 chrM
            # has the same length but a different circular origin.
            sequence = (
                optional_probe(fasta_mito, str(ref.expanduser()), name)
                if fai and ref is not None
                else None
            )
            non_rcrs = not sequence or sequence_md5(sequence) != RCRS_MD5
        if non_rcrs:
            if exact:
                raise UsageError(
                    "--no-merge requires an rCRS reference for chrM genes."
                )
            # Not the rCRS (e.g. hg19's Yoruba chrM): target the whole contig.
            lengths["chrM"] = fai.get(name, lengths["chrM"])
            loci = [
                panel.Locus("chrM", 0, lengths["chrM"], x.symbol)
                if x.chrom == "chrM"
                else x
                for x in loci
            ]
            warn(
                "panel_chrm_not_rcrs",
                f"Could not confirm {name} is the rCRS; targeting all of it.",
            )
    return loci, lengths, contig_names


def run_panel_bed(params: HealthPanelBedParams) -> None:
    if params.list_presets:
        _list_presets()
        return
    fai, ref_build = _reference(params)
    if params.build and ref_build and params.build != ref_build:
        raise UsageError(f"--ref is {ref_build}, not --build {params.build}.")
    notes, names = _panel_genes(params, params.build or ref_build)
    build = notes.build
    loci, label = _resolve_loci(params, notes, names)
    loci, lengths, contig_names = _match_reference(
        loci, notes, fai, params.no_merge, params.ref
    )
    genes = len({x.symbol for x in loci})
    pad_kb = params.pad_kb
    pad = round(pad_kb * 1000)
    tag = f"pad{pad_kb:g}kb".replace(".", "p")
    if params.no_merge:
        tag = "exact"
    if params.control_pool is not None:
        from wgsextract_cli.commands.health._panel_bed_controls import select_controls

        seed = params.seed or 0
        loci += select_controls(loci, notes, contig_names, params.control_pool, seed)
        tag += f"_controls{params.control_pool}_seed{seed}"
    merged = panel.build_targets(loci, pad, lengths)
    targets = panel.exact_targets(loci, lengths) if params.no_merge else merged
    target_bases = sum(t.end - t.start for t in merged)
    genome = sum(notes.contigs.values())
    fraction = target_bases / genome

    outdir = Path(params.outdir or Path.cwd()).expanduser().absolute()
    outdir.mkdir(parents=True, exist_ok=True)
    bed_path = outdir / f"panel_{'_'.join(label)}_{build}_{tag}.bed"
    with (
        safe_output(bed_path) as staged,
        open(staged, "w", encoding="utf-8", newline="\n") as stream,
    ):
        stream.write(panel.bed_text(targets, contig_names))

    result = current_result()
    metrics: dict[str, Scalar] = {
        "build": build,
        "loci": genes,
        "targets": len(targets),
        "target_bases": target_bases,
        "genome_fraction": round(fraction, 6),
        "pad_bases": pad,
    }
    if params.control_pool is not None:
        metrics.update(control_genes=params.control_pool, seed=params.seed or 0)
    result.add_output(bed_path, "panel_bed", kind="bed", metrics=metrics)
    result.add_metrics(**metrics)
    result.set_manifest_stem(bed_path.with_suffix(""))

    design = f"±{pad_kb:g} kb"
    if params.no_merge:
        design = "exact spans"
        if params.control_pool is not None:
            design += f", including {params.control_pool} controls"
    human_output(
        f"{genes} {'locus' if genes == 1 else 'loci'} in {len(targets)} "
        f"region{'s' * (len(targets) != 1)} of {build} ({design}): "
        f"{target_bases / 1e6:.2f} Mb, {fraction:.2%} of the "
        f"{genome / 1e9:.2f} Gb genome."
    )
    if not params.no_merge and fraction > panel.WARN_FRACTION:
        warn(
            "panel_too_large",
            f"The panel is {fraction:.1%} of the genome; adaptive sampling "
            f"enriches poorly above {panel.WARN_FRACTION:.0%} (ONT). Use fewer "
            "genes or less padding.",
            genome_fraction=round(fraction, 6),
        )
    elif not params.no_merge and fraction > panel.RECOMMENDED_FRACTION:
        human_output(
            f"Enrichment is best under {panel.RECOMMENDED_FRACTION:.0%} of the "
            "genome; consider fewer genes or less padding."
        )
    human_output(f"BED: {bed_path}")
    if not fai:
        human_output(
            "Contigs are named chr1..chrM; give --ref with the FASTA MinKNOW uses "
            "if it names them otherwise."
        )


__all__ = ["run_panel_bed"]
