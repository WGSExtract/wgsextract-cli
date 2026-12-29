import argparse
import logging
import os
import subprocess
import tempfile
import zipfile
import zlib
from os import fspath
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.ref import (
    RefCheckParams,
    RefIndexParams,
    RefListParams,
)
from wgsextract_cli.commands._messages.ref import LOG_MESSAGES
from wgsextract_cli.core import bwa_mem2, execution_context, online_only
from wgsextract_cli.core.annotation_resources import genome_bytes
from wgsextract_cli.core.bgzf import open_decompressed
from wgsextract_cli.core.builds import build_from_path, canonical_build, display_build
from wgsextract_cli.core.constants import MODEL_TAGS_BY_CODE, REFERENCE_MODELS
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.download_progress import format_bytes, redact_urls
from wgsextract_cli.core.gene_map import are_gene_maps_installed
from wgsextract_cli.core.network_policy import NetworkRestricted
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.pixi_tools import _join_command
from wgsextract_cli.core.ref_library.assets import (
    fasta_prefix,
    n_count_paths,
    online_only_fasta_candidates,
    read_fai_lengths,
    reference_dict_path,
    reference_genomes_dir,
    reference_work_lock,
    sequence_signature,
    verify_sequence_signature,
)
from wgsextract_cli.core.ref_library.catalog import (
    PINNED_GENOME_SIZES,
    available_genomes_for,
    get_available_genomes,
    get_genome_status,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    verify_if_recorded,
)
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.ref_library.layout import download_path
from wgsextract_cli.core.ref_library.ncount import write_n_count_files
from wgsextract_cli.core.ref_library.processing import has_ref_ns
from wgsextract_cli.core.ref_library.remote_sizes import cached_sizes, refresh_sizes
from wgsextract_cli.core.ref_library.removal import genome_removal_token
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import (
    current_result,
    file_snapshot,
    human_output,
    record_changed_files,
    warn,
)
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import verify_paths_exist


def download_url_fasta(raw_url: str, out_path: Path) -> None:
    out = fspath(out_path)
    if Path(out).is_dir():
        raise WGSExtractError(f"Output path is a directory: {out}")

    url = redact_urls(raw_url)
    logging.info(LOG_MESSAGES["ref_downloading"].format(url=url, path=out))
    if not download_file(raw_url, out):
        raise WGSExtractError(f"Download failed: {url} -> {out}")
    current_result().add_output(out, "download")
    manifest = manifest_path(Path(out))
    if manifest.is_file():
        current_result().add_output(manifest, "download_manifest")


def run_index(params: RefIndexParams) -> None:
    if params.dense_sa:
        from .dense_sa import run_dense_sa

        run_dense_sa(params)
        return
    aligner = params.aligner or "bwa"
    verify_dependencies(["samtools", aligner])
    log_dependency_info(["samtools", aligner])
    if not params.ref:
        raise UsageError("--ref is required.")
    ref = fspath(params.ref)
    verify_paths_exist({"--ref": ref})
    with online_only.reference_read(ref), reference_work_lock(Path(ref)):
        _index_reference(ref, aligner, params)


def _index_reference(ref: str, aligner: str, params: RefIndexParams) -> None:
    from wgsextract_cli.core.atomic_output import atomic_output
    from wgsextract_cli.core.fasta_index import build_fasta_indexes

    verify_paths_exist({"--ref": ref})
    verify_if_recorded(Path(ref))

    logging.debug(f"Resolved reference: {str(absolute_path(ref))}")
    logging.info(LOG_MESSAGES["ref_indexing"].format(path=ref))
    # Only this FASTA's sidecars: its directory may hold other genomes.
    ref_dir, prefix = Path(ref).parent, Path(fasta_prefix(ref)).name
    before = file_snapshot(ref_dir, prefix=prefix, recursive=False)
    try:
        logging.info("Indexing FASTA with samtools faidx...")
        build_fasta_indexes(ref)

        out_dict = fasta_prefix(ref) + ".dict"
        logging.info(LOG_MESSAGES["ref_creating_dict"].format(path=out_dict))
        with atomic_output(out_dict, retire_indexes=False) as staged_dict:
            run_command(["samtools", "dict", ref, "-o", staged_dict])

        _ensure_custom_n_counts(ref)

        if aligner == "minimap2":
            from wgsextract_cli.core.alignment.minimap2_index import build_index

            build_index(Path(ref), params.preset or "", params.threads)
        elif aligner == "bwa-mem2":
            bwa_mem2.ensure_index(ref, download=bool(params.download))
        else:
            logging.info("Indexing FASTA with bwa index (required for alignment)...")
            from wgsextract_cli.core.alignment.bwa_index import ensure_index

            ensure_index(ref, runner=run_command)

        logging.info("Indexing complete.")
    except NetworkRestricted:
        raise
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(f"Indexing failed: {e}") from e
    record_changed_files(
        ref_dir, before, "reference_index", prefix=prefix, recursive=False
    )
    current_result().set_reference(ref)


def _ensure_custom_n_counts(ref: str) -> None:
    """For custom / non-catalog reference genomes not in the shipped N-count table,
    write <ref>_ncnt.csv and <ref>_nbin.csv alongside .fai and .dict during indexing."""
    from wgsextract_cli.core.ref_library import ncount_table

    ncnt_path, nbin_path = n_count_paths(ref)
    if Path(ncnt_path).is_file() and Path(nbin_path).is_file():
        return
    table = ncount_table.load_table([str(Path(ref).parent)])
    if any(entry.reference == Path(ref).name for entry in table):
        return
    logging.info(LOG_MESSAGES["analyzing_ns"].format(path=ref))
    totals = write_n_count_files(ref, ncnt_path, nbin_path)
    logging.info(
        f"Counted Ns for custom reference {Path(ref).name}: "
        f"{totals.n_count:,} N across {totals.sequences} sequences."
    )


def _run_count_ns(params: RefCheckParams) -> None:
    """Write <ref>_ncnt.csv / <ref>_nbin.csv next to the FASTA, or into --outdir."""
    if not params.ref:
        raise UsageError("--ref is required.")
    ref = fspath(params.ref)

    verify_paths_exist({"--ref": ref})

    outdir = fspath(params.outdir) if params.outdir else None
    if outdir:
        Path(outdir).mkdir(parents=True, exist_ok=True)
    ncnt_path, nbin_path = n_count_paths(ref, outdir)

    logging.info(LOG_MESSAGES["analyzing_ns"].format(path=ref))
    try:
        totals = write_n_count_files(ref, ncnt_path, nbin_path)
    except (OSError, EOFError, ValueError) as e:
        hint = "" if outdir else " Pass --outdir to write the N-count files elsewhere."
        raise WGSExtractError(f"N-counting failed: {e}.{hint}") from e

    pct = totals.n_count / totals.length * 100 if totals.length else 0.0
    logging.info(
        f"{totals.sequences} sequences, {totals.length:,} bp, "
        f"{totals.n_count:,} N ({pct:.2f}%) in {totals.large_runs} runs "
        f">300 bp and {totals.small_runs} shorter runs."
    )
    logging.info(f"Wrote {ncnt_path}")
    logging.info(f"Wrote {nbin_path}")
    result = current_result()
    result.add_output(ncnt_path, "n_counts")
    result.add_output(nbin_path, "n_bins")
    result.set_reference(ref)
    result.add_metrics(
        sequences=totals.sequences,
        length=totals.length,
        n_count=totals.n_count,
        large_n_runs=totals.large_runs,
        small_n_runs=totals.small_runs,
    )


def _check_fasta_index(ref: str) -> dict[str, int]:
    """Index the FASTA into a temporary .fai (and .gzi) and compare them with the
    existing ones, which are written if missing. Returns the contig lengths."""
    from wgsextract_cli.core.atomic_output import publish_new_output_set
    from wgsextract_cli.core.sidecar_permissions import apply_source_read_mode

    sidecars = {".fai": "--fai-idx"} | (
        {".gzi": "--gzi-idx"} if ref.endswith(".gz") else {}
    )
    with tempfile.TemporaryDirectory(
        dir=Path(ref).parent, prefix=".wgse_verify_"
    ) as tmp:
        fresh = {ext: Path(tmp, "ref" + ext) for ext in sidecars}
        cmd = ["samtools", "faidx"]
        for ext, flag in sidecars.items():
            cmd += [flag, str(fresh[ext])]
        try:
            run_command([*cmd, ref], capture_output=True)
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"Samtools faidx check failed: {e}") from e
        missing = {}
        for ext, new in fresh.items():
            existing = Path(ref + ext)
            if not existing.exists():
                apply_source_read_mode(new, ref)
                missing[new] = existing
            elif existing.read_bytes() != new.read_bytes():
                raise WGSExtractError(
                    f"{existing} doesn't match {Path(ref).name}: it was made for "
                    f"another version of the file. Delete it and run "
                    f"'wgsextract ref index --ref {ref}'."
                )
        publish_new_output_set(missing)
        for existing in missing.values():
            current_result().add_output(existing, "reference_index")
    lengths = read_fai_lengths(ref)
    if not lengths:
        raise WGSExtractError(f"samtools faidx did not produce {ref}.fai")
    return lengths


def _check_dict_matches(ref: str, lengths: dict[str, int]) -> None:
    """The sequence dictionary, if there is one, must list the FASTA's contigs."""
    dict_path = Path(reference_dict_path(ref))
    if not dict_path.exists():
        return
    listed = {}
    for line in dict_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("@SQ"):
            tags = dict(f.split(":", 1) for f in line.split("\t")[1:] if ":" in f)
            name = tags.get("SN", "")
            if name in listed:
                raise WGSExtractError(f"{dict_path} has duplicate contig {name!r}.")
            listed[name] = int(tags.get("LN", 0))
    if listed != lengths:
        raise WGSExtractError(
            f"{dict_path} doesn't match {Path(ref).name}'s contigs. Delete it and "
            f"run 'wgsextract ref index --ref {ref}'."
        )


def cmd_check(args: argparse.Namespace) -> None:
    if "outdir" not in getattr(args, "_explicit_dests", set()):
        args.outdir = None  # configured output_directory must not relocate sidecars
    _cli_check(args)


def run_check(params: RefCheckParams) -> None:
    if params.count_ns:
        _run_count_ns(params)
        return
    verify_dependencies(["samtools"])
    log_dependency_info(["samtools"])
    if not params.ref:
        raise UsageError("--ref is required.")
    ref = fspath(params.ref)

    # Resolve a directory without verifying; _verify_reference handles the reads.
    library = ReferenceLibrary(ref, "", skip_full_search=True, verify_download=False)
    resolved_ref = library.fasta or ref
    logging.debug(f"Resolved reference: {resolved_ref}")
    if not Path(resolved_ref).is_file():
        raise WGSExtractError(f"Reference file not found: {resolved_ref}")
    with reference_work_lock(Path(resolved_ref)):
        _verify_reference(resolved_ref)


def _verify_reference(resolved_ref: str) -> None:
    fasta = Path(resolved_ref)
    if execution_context.current().cli_run:
        online_only.refuse_cli_reference_reads(online_only_fasta_candidates(fasta))
    verify_if_recorded(fasta)
    logging.info(LOG_MESSAGES["ref_verifying"].format(path=resolved_ref))

    # 1. Compression integrity
    if resolved_ref.endswith(".gz"):
        logging.info(LOG_MESSAGES["ref_gzip_test"])
        try:
            # Reading it all checks every member's CRC and length, as gzip -t.
            with open_decompressed(resolved_ref) as f:
                while f.read(1 << 20):
                    pass
        except (OSError, EOFError, zlib.error, zipfile.BadZipFile) as e:
            raise WGSExtractError(f"Gzip integrity check failed: {e}") from e
        logging.info(LOG_MESSAGES["ref_gzip_ok"])

    # 2. FASTA index: index afresh beside the reference and compare, so a stale
    # .fai/.gzi (from another version of the file) fails, not just a broken one.
    logging.info(LOG_MESSAGES["ref_faidx_check"])
    lengths = _check_fasta_index(resolved_ref)
    logging.info(LOG_MESSAGES["ref_faidx_ok"])
    _check_dict_matches(resolved_ref, lengths)

    # 3. Sequence dictionary signature against the library catalog (if known)
    filename = Path(resolved_ref).name
    signature = sequence_signature(lengths)
    expected = next(
        (g.get("md5") for g in get_available_genomes() if g["final"] == filename),
        None,
    )
    current_result().set_reference(resolved_ref)
    current_result().add_metrics(contigs=len(lengths), signature=signature)
    if expected:
        logging.info(f"Verifying sequence dictionary signature for {filename}...")
        verify_sequence_signature(filename, lengths, expected)
        logging.info("Sequence dictionary signature: OK")
    else:
        logging.info(f"Sequence dictionary signature: {signature}")

    if not Path(reference_dict_path(resolved_ref)).exists():
        warn(
            "dict_missing",
            f"No sequence dictionary {reference_dict_path(resolved_ref)}; "
            "run 'wgsextract ref index' if GATK tools need it.",
            path=reference_dict_path(resolved_ref),
        )

    logging.info(LOG_MESSAGES["ref_valid"].format(filename=filename))


def _catalog_build(genome: dict[str, str]) -> str | None:
    model = REFERENCE_MODELS.get(genome.get("md5", ""))
    return canonical_build(model[0]) if model else build_from_path(genome["final"])


def _vep_cache(genome: dict[str, str], reflib_dir: str) -> str | None:
    """The listing's VEP label: ``VEP-GRCh37``/``VEP-GRCh38`` when a human
    genome's assembly has a cache in the library, ``VEP-Cache`` for a dog or
    cat one, else None."""
    bn = genome["final"].upper()
    # The catalog's signature says the build when the file name doesn't
    # (human_g1k_v37). VEP caches exist for GRCh37 and GRCh38 only.
    assembly = {"hg38": "GRCh38", "hg19": "GRCh37"}.get(
        _catalog_build(genome) or "", ""
    )
    if assembly:
        species = "homo_sapiens"
    elif "GSD" in bn or "DOG" in bn:
        species = "canis_lupus_familiaris"
    elif "FCA126" in bn or "CAT" in bn:
        species = "felis_catus"
    else:
        return None
    # Ensembl VEP's cache, or vep-rs's in its own folder.
    paths = [
        Path(reflib_dir, "vep", species),
        Path(reflib_dir, "vep", "vep-rs", species),
    ]
    paths = [p for p in paths if p.is_dir()]
    if not paths:
        return None
    if not assembly:
        return "VEP-Cache"
    # Any [version]_[assembly] folder.
    if any(assembly in d for p in paths for d in os.listdir(p)):
        return f"VEP-{assembly}"
    return None


def _annotation_resources(reflib_dir: str) -> dict[str, dict[str, bool]]:
    def any_of(stem: str, *exts: str) -> bool:
        return any(download_path(reflib_dir, stem + ext).exists() for ext in exts)

    return {
        build: {
            "clinvar": any_of(f"clinvar_{build}", ".vcf.gz"),
            "revel": any_of(f"revel_{build}", ".tsv.gz"),
            "phylop": any_of(f"phylop_{build}", ".bw", ".tsv.gz"),
            "gnomad": any_of(f"gnomad_{build}", ".vcf.bgz", ".vcf.gz", ".tsv.gz"),
        }
        for build in ("hg19", "hg38")
    }


def _genome_index_labels(fasta: Path) -> list[str]:
    """Short labels for the index sets currently present beside a reference FASTA."""
    if not fasta.is_file():
        return []
    path_str = str(fasta)
    found: list[str] = []
    has_fai = Path(path_str + ".fai").is_file()
    needs_gzi = path_str.endswith(".gz")
    has_gzi = (not needs_gzi) or Path(path_str + ".gzi").is_file()
    has_dict = Path(reference_dict_path(path_str)).is_file()
    if has_fai and has_gzi and has_dict:
        found.append("FASTA")
    elif has_fai or (needs_gzi and Path(path_str + ".gzi").is_file()) or has_dict:
        found.append("FASTA (partial)")
    if all(
        Path(path_str + ext).is_file()
        for ext in (".amb", ".ann", ".bwt", ".pac", ".sa")
    ):
        found.append("BWA")
    if bwa_mem2.has_index(path_str):
        found.append("BWA-MEM2")
    elif bwa_mem2.has_bwa_mem3_index(path_str):
        found.append("BWA-MEM3")
    return found


def _library_needed_genomes() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return ``(by_file_lower, by_build_lower)`` mapping to My Genomes sample names."""
    by_file: dict[str, list[str]] = {}
    by_build: dict[str, list[str]] = {}
    try:
        from wgsextract_cli.core.mygenomes.library import entries, entry_files

        for ent in entries():
            if ent.kind != "genome":
                continue
            label = ent.name or ent.id
            for view in entry_files(ent):
                if not view.exists or view.file.role != "alignment":
                    continue
                stats = view.file.stats or {}
                ref_name = str(stats.get("ref") or "").strip().lower()
                if ref_name:
                    names = by_file.setdefault(Path(ref_name).name, [])
                    if label not in names:
                        names.append(label)
                build = str(stats.get("build") or "").strip().lower()
                if build:
                    names = by_build.setdefault(build, [])
                    if label not in names:
                        names.append(label)
    except Exception:
        pass
    return by_file, by_build


def run_list(params: RefListParams) -> None:
    """The catalog's genomes with their state in the library, and its
    annotation data, as ``details`` and the CLI's table."""
    if params.dense_sa:
        from .dense_sa import list_dense_sa

        list_dense_sa(params)
        return
    reflib_dir = "" if params.catalog_only else str(params.library())
    catalog = available_genomes_for(get_available_genomes, reflib_dir or None)
    library = Path(reflib_dir)
    genomes_dir = Path(reference_genomes_dir(reflib_dir)) if reflib_dir else Path()
    remote = (
        refresh_sizes(library, (g["url"] or "" for g in catalog))
        if params.remote_sizes
        else cached_sizes(library)
        if reflib_dir
        else {}
    )
    needed_by_file, needed_by_build = (
        _library_needed_genomes() if reflib_dir else ({}, {})
    )
    genomes = []
    vep_labels: list[str | None] = []
    for g in catalog:
        status = (
            get_genome_status(g["final"], reflib_dir, require_gzi=True)
            if reflib_dir
            else "unknown"
        )
        size_bytes = genome_bytes(g["final"], reflib_dir)
        terms = g.get("terms")
        vep_labels.append(_vep_cache(g, reflib_dir) if reflib_dir else None)
        indexes = (
            _genome_index_labels(genomes_dir / g["final"])
            if reflib_dir and status in ("installed", "unindexed")
            else []
        )
        build_str = _catalog_build(g)
        needed_names = list(needed_by_file.get(g["final"].lower(), ()))
        if not needed_names and g.get("code"):
            needed_names = list(needed_by_file.get(str(g["code"]).lower(), ()))
        if not needed_names and "(Rec)" in str(g.get("label") or "") and build_str:
            needed_names = list(needed_by_build.get(build_str.lower(), ()))
        genomes.append(
            {
                "code": g["code"],
                "tag": g.get("tag") or MODEL_TAGS_BY_CODE.get(g["code"], ""),
                "label": g["label"],
                "source": g.get("source"),
                "file": g["final"],
                "url": g.get("url"),
                "terms": dict(terms) if terms is not None else None,
                "description": g.get("description") or "",
                "sn_count": g.get("sn_count"),
                "build": build_str,
                "status": status,
                "indexes": indexes,
                "needed_by": needed_names,
                "size_bytes": size_bytes,
                "size": format_bytes(size_bytes) if size_bytes else "",
                "removal_token": genome_removal_token(
                    genomes_dir, g["final"], library=library
                )
                if reflib_dir and status != "missing"
                else None,
                "remote_bytes": (
                    remote.get(g.get("url") or "")
                    or g.get("size")
                    or PINNED_GENOME_SIZES.get(g.get("url") or "")
                ),
                # Bootstrap ships every catalog genome's N-counts; they matter
                # once it's here.
                "n_counts": bool(reflib_dir)
                and status != "missing"
                and has_ref_ns(g["final"], reflib_dir),
                "y_par_masked": g.get("y_par_masked"),
                "vep_cache": vep_labels[-1] is not None,
            }
        )
    gene_maps = bool(reflib_dir) and are_gene_maps_installed(reflib_dir)
    builds = _annotation_resources(reflib_dir) if reflib_dir else {}
    current_result().set_details(
        {
            "library": reflib_dir,
            "genomes_dir": str(genomes_dir) if reflib_dir else "",
            "genomes": genomes,
            "resources": {"gene_maps": gene_maps, **builds} if reflib_dir else {},
        }
    )

    rule = "-" * 108
    if reflib_dir:
        human_output(f"\nREFERENCE LIBRARY: {reflib_dir}")
        if not library.is_dir():
            human_output("  (this folder does not exist yet; ref get can create it)")
    else:
        human_output("\nREFERENCE CATALOG (local status not checked)")
    human_output(rule)
    human_output(
        f"{'#':>3}  {'CODE':<16} {'GENOME':<32} {'TAG':<10} {'STATUS':<14} {'SIZE':<10} {'DETAILS'}"
    )
    human_output(rule)

    # Collapse mirror rows in the human table (preserving each genome's first
    # 1-based catalog index and code, both of which `ref get` accepts).
    grouped: list[tuple[int, dict[str, object], str | None, int]] = []
    by_code: dict[str, int] = {}
    for catalog_index, (row, vep) in enumerate(
        zip(genomes, vep_labels, strict=True), start=1
    ):
        key = str(row["code"] or row["file"]).upper()
        if key in by_code:
            pos = by_code[key]
            idx, first_row, first_vep, count = grouped[pos]
            grouped[pos] = (idx, first_row, first_vep, count + 1)
        else:
            by_code[key] = len(grouped)
            grouped.append((catalog_index, row, vep, 1))

    status_labels = {
        "installed": "installed",
        "missing": "not installed",
        "incomplete": "incomplete",
        "unindexed": "unindexed",
        "unknown": "not checked",
    }
    for catalog_index, row, vep, mirror_count in grouped:
        details = ["N-counts"] if row["n_counts"] else []
        if row["y_par_masked"] is True:
            details.append("Y-PAR masked")
        elif row["y_par_masked"] is False:
            details.append("Y-PAR unmasked")
        if vep:
            details.append(vep)
        if mirror_count > 1:
            details.append(f"{mirror_count} mirrors")
        raw_status = str(row["status"])
        status_text = status_labels.get(raw_status, raw_status)
        size_text = str(row["size"] or "")
        remote_bytes = row["remote_bytes"]
        if not size_text and isinstance(remote_bytes, int) and remote_bytes > 0:
            size_text = f"~{format_bytes(remote_bytes)}"
        label = str(row["label"])
        if len(label) > 32:
            label = label[:29] + "..."
        human_output(
            f"{catalog_index:>3}  {str(row['code']):<16} {label:<32} "
            f"{str(row['tag']):<10} {status_text:<14} {size_text:<10} "
            f"{', '.join(details)}"
        )

    human_output(rule)
    if reflib_dir:

        def installed(flag: bool) -> str:
            return "installed" if flag else "not installed"

        human_output(
            f"{'Gene Maps (GRCh37 / GRCh38)':<54} {'':<10} {installed(gene_maps)}"
        )
        names = {"clinvar": "ClinVar", "revel": "REVEL", "phylop": "PhyloP"}
        for build, found in builds.items():
            build_name = display_build(build) or build
            for key, flag in found.items():
                name = f"{names.get(key, 'gnomAD')} ({build_name})"
                human_output(f"{name:<54} {'':<10} {installed(flag)}")
        human_output(rule)

    install = "wgsextract ref get <CODE>"
    if reflib_dir and params.ref is not None:
        install += f" {_join_command(['--ref', reflib_dir])}"
    human_output(f"Install a genome with: {install}")
    human_output("Use the CODE or # column to select a genome.")


cmd_index = cli_handler(RefIndexParams, run_index)
_cli_check = cli_handler(RefCheckParams, run_check)
cmd_list = cli_handler(RefListParams, run_list)
