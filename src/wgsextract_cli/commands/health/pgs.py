"""Research-only polygenic scoring."""

from __future__ import annotations

import csv
import gzip
import json
import logging
import tempfile
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.api._runtime import cancel_event, report
from wgsextract_cli.api._specs.health import HealthPgsParams
from wgsextract_cli.core import (
    ancestry_reference,
    pgs,
    pgs_plink,
    pgs_reference,
    variant_confidence,
)
from wgsextract_cli.core import reference_evidence as evidence
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.network_policy import DownloadRequired
from wgsextract_cli.core.raw.reader import is_cfasta_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import is_vcf_path
from wgsextract_cli.policy import (
    require_allowed_pgs_license_text,
    require_allowed_pgs_score,
)


def _is_microarray_raw(path: Path) -> bool:
    """True when *path* is neither a cFASTA nor a VCF/BCF file."""
    return not is_cfasta_path(path) and not is_vcf_path(path)


def _vcf_header_matches_imputed_sample(vcf_path: Path, expected_sample: str) -> bool:
    """True when *vcf_path* carries ``##wgsextract_imputation=`` for *expected_sample*."""
    if not vcf_path.is_file() or vcf_path.stat().st_size == 0:
        return False
    opener = gzip.open if vcf_path.suffix in (".gz", ".bgz") else open
    has_imputation_tag = False
    try:
        with opener(vcf_path, "rt", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if line.startswith("##wgsextract_imputation="):
                    has_imputation_tag = True
                elif line.startswith("#CHROM"):
                    samples = line.rstrip("\r\n").split("\t")[9:]
                    return has_imputation_tag and expected_sample in samples
                elif not line.startswith("#"):
                    break
    except OSError:
        return False
    return False


def _manifest_record_matches_file(item: dict[str, object], path: Path) -> bool:
    """Verify a manifest file record against *path*'s size, mtime and fingerprint."""
    from datetime import datetime

    from wgsextract_cli.core.results import fingerprint

    try:
        resolved = str(path.expanduser().resolve())
        recorded_path = str(Path(str(item.get("path", ""))).expanduser().resolve())
    except OSError:
        return False
    if recorded_path != resolved:
        return False
    try:
        stat_info = path.stat()
    except OSError:
        return False
    recorded_size = item.get("size_bytes")
    if recorded_size is None or int(str(recorded_size)) != stat_info.st_size:
        return False
    recorded_mtime = item.get("mtime")
    if not isinstance(recorded_mtime, str) or not recorded_mtime:
        return False
    actual_mtime = datetime.fromtimestamp(stat_info.st_mtime, UTC).isoformat()
    if recorded_mtime != actual_mtime:
        return False
    recorded_fp = item.get("fingerprint")
    if not isinstance(recorded_fp, str) or not recorded_fp:
        return False
    actual_fp = fingerprint(path)
    return actual_fp is not None and actual_fp == recorded_fp


_ALL_AUTOSOMES = frozenset(f"chr{i}" for i in range(1, 23))


def _manifest_imputation_settings_compatible(
    payload: dict[str, Any],
    output_item: dict[str, Any],
    *,
    required_chroms: frozenset[str] = _ALL_AUTOSOMES,
) -> bool:
    """Verify the cached imputation run covered *required_chroms* with
    PGS-compatible quality thresholds (not a single-chromosome or filtered subset)."""
    metrics: dict[str, Any] = {}
    for source in (payload.get("metrics"), output_item.get("metrics")):
        if isinstance(source, dict):
            metrics.update(source)
    raw_chroms = metrics.get("chromosomes")
    if not isinstance(raw_chroms, str) or not raw_chroms.strip():
        return False
    covered = {
        c if c.startswith("chr") else f"chr{c}"
        for part in raw_chroms.split(",")
        if (c := part.strip())
    }
    if not (required_chroms <= covered):
        return False
    if metrics.get("min_info") is not None:
        return False
    min_gp = metrics.get("min_gp")
    if min_gp is not None:
        try:
            if float(min_gp) > 0.95:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _manifest_matches_raw_imputation(vcf_path: Path, raw_input: Path) -> bool:
    """Require a successful sibling result manifest confirming *vcf_path* was
    imputed from the current *raw_input* (matching path, size, mtime, fingerprint,
    autosomal chromosome coverage, and compatible thresholds)."""
    from wgsextract_cli.core import online_only, read_scope
    from wgsextract_cli.core.results import manifest_path_for

    manifest = manifest_path_for(vcf_path)
    if (
        not read_scope.may_follow(manifest)
        or not online_only.may_read(manifest)
        or not manifest.is_file()
    ):
        return False
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if payload.get("status") != "ok":
        return False
    inputs = payload.get("inputs") or []
    matched_input = any(
        isinstance(item, dict)
        and item.get("role") == "raw_input"
        and _manifest_record_matches_file(item, raw_input)
        for item in inputs
    )
    if not matched_input:
        return False
    outputs = payload.get("outputs") or []
    return any(
        isinstance(item, dict)
        and item.get("role") == "imputed_variants"
        and _manifest_record_matches_file(item, vcf_path)
        and _manifest_imputation_settings_compatible(payload, item)
        for item in outputs
    )


def _find_existing_imputed_vcf(raw_input: Path, outdir: Path) -> Path | None:
    """Locate an existing imputed VCF previously created from *raw_input*."""
    from wgsextract_cli.core import online_only, read_scope
    from wgsextract_cli.core.microarray.raw_to_vcf import _sanitize_sample_name

    stem = input_stem(raw_input)
    expected_sample = _sanitize_sample_name(raw_input)
    raw_mtime = raw_input.stat().st_mtime if raw_input.is_file() else 0.0
    candidates = (
        outdir / f"{stem}_imputed.vcf.gz",
        raw_input.parent / f"{stem}_imputed.vcf.gz",
        outdir / f"{stem}_imputed" / "imputed.vcf.gz",
        raw_input.parent / f"{stem}_imputed" / "imputed.vcf.gz",
        outdir / "imputed.vcf.gz",
        raw_input.parent / "imputed.vcf.gz",
    )
    for candidate in candidates:
        if not read_scope.may_follow(candidate) or not online_only.may_read(candidate):
            continue
        if not _vcf_header_matches_imputed_sample(candidate, expected_sample):
            continue
        if candidate.stat().st_mtime < raw_mtime:
            continue
        if not _manifest_matches_raw_imputation(candidate, raw_input):
            continue
        return candidate
    return None


def run_auto_impute(impute_params: Any) -> Any:
    from wgsextract_cli.api._runtime import execute
    from wgsextract_cli.commands.call.imputation import run_impute

    return execute(impute_params, run_impute)


def _resolve_microarray_imputed_vcf(
    params: HealthPgsParams, outdir: Path
) -> tuple[Path, bool]:
    """Return ``(imputed_vcf, newly_imputed)`` for a consumer microarray input."""
    if params.build != "GRCh38":
        raise UsageError(
            "Microarray PGS scoring imputes to GRCh38; pass --build GRCh38."
        )
    existing = _find_existing_imputed_vcf(params.input, outdir)
    if existing is not None:
        logging.info("Reusing existing imputed VCF for PGS: %s", existing)
        return existing, False
    report("pgs", "Imputing microarray raw file to GRCh38 VCF before scoring")
    from wgsextract_cli.api._specs.call_variants import CallImputeParams

    impute_outdir = outdir / f"{input_stem(params.input)}_imputed"
    impute_result = run_auto_impute(
        CallImputeParams(
            raw_input=params.input,
            ref=params.ref,
            outdir=impute_outdir,
            emit_raw=False,
        )
    )
    imputed_vcf = next(
        (
            Path(out.path)
            for out in impute_result.outputs
            if out.role == "imputed_variants"
        ),
        impute_outdir / "imputed.vcf.gz",
    )
    if not imputed_vcf.is_file():
        raise WGSExtractError(f"Automatic imputation did not produce {imputed_vcf}.")
    return imputed_vcf, True


def _resolve_pgs_build(
    params: HealthPgsParams, *, is_cfasta: bool, is_microarray: bool
) -> Literal["GRCh37", "GRCh38"]:
    """Determine ``GRCh37`` or ``GRCh38`` from ``--build`` or the input file."""
    from wgsextract_cli.core.pgs_inputs import resolve_pgs_input_build

    resolved = resolve_pgs_input_build(
        params.input,
        params.build,
        is_cfasta=is_cfasta,
        is_microarray=is_microarray,
    )
    return "GRCh37" if resolved == "GRCh37" else "GRCh38"


def run_pgs(params: HealthPgsParams) -> None:
    is_cfasta = is_cfasta_path(params.input)
    is_microarray = _is_microarray_raw(params.input)
    resolved_build = _resolve_pgs_build(
        params, is_cfasta=is_cfasta, is_microarray=is_microarray
    )
    if params.build is None:
        params = replace(params, build=resolved_build)
    if is_microarray and resolved_build != "GRCh38":
        raise UsageError(
            "Microarray PGS scoring imputes to GRCh38; pass --build GRCh38."
        )
    if params.confident_bed and not params.ref and not is_cfasta:
        raise UsageError("--confident-bed requires an indexed --ref FASTA.")
    tools = [
        *([] if is_cfasta else ["bcftools"]),
        *(["plink2"] if params.plink2_check else []),
    ]
    if tools:
        verify_dependencies(tools)
    outdir = (params.outdir or params.input.parent).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    scorings = _scoring_files(params, outdir)
    confident = (
        pgs.ConfidentBed(params.confident_bed, resolved_build)
        if params.confident_bed
        else None
    )
    result = current_result()
    effective_params = params
    if is_microarray:
        imputed_vcf, newly_imputed = _resolve_microarray_imputed_vcf(params, outdir)
        effective_params = replace(params, input=imputed_vcf)
        result.add_input(params.input, "raw_input")
        result.add_input(imputed_vcf, "imputed_vcf")
        warn(
            "pgs_imputed_microarray",
            "Polygenic scores computed from an imputed microarray are less accurate "
            "than scores from direct whole-genome sequencing (VCF/gVCF/cFASTA).",
            source=str(params.input),
            imputed_vcf=str(imputed_vcf),
            reused_existing_imputation=not newly_imputed,
        )
    else:
        result.add_input(params.input, "cfasta" if is_cfasta else "vcf")
    for scoring in scorings:
        result.add_input(scoring.path, "pgs_scoring_file")
    if params.confident_bed:
        result.add_input(params.confident_bed, "confident_bed")
    if params.ref:
        result.add_input(params.ref, "reference")
    report("pgs", "Loading calls at scoring sites")
    results = []
    with (
        tempfile.TemporaryDirectory(prefix=".pgs-", dir=scratch_parent(outdir)) as work,
        ExitStack() as handles,
    ):
        reference = pgs.Reference(params.ref, params.build) if params.ref else None
        if reference is not None:
            handles.callback(reference.close)
        directory = Path(work)
        genotypes = pgs.Genotypes(
            effective_params.input,
            directory / "calls.sqlite",
            effective_params.sample,
            resolved_build,
            scorings,
        )
        handles.callback(genotypes.close)
        states = (
            None
            if is_cfasta
            else _reference_evidence(effective_params, genotypes, reference, directory)
        )
        projection = _Projection()
        for index, scoring in enumerate(scorings):
            calibration, reference_problem = _calibration(scoring, effective_params)
            report("pgs", "Matching alleles and summing effect dosages")
            plink_work = directory / f"plink-{index}"
            if params.plink2_check:
                plink_work.mkdir()
            matched_file = plink_work / "matched.tsv" if params.plink2_check else None
            data = pgs.score(
                scoring,
                genotypes,
                confident=confident,
                reference=reference,
                min_match=params.min_match if params.min_match is not None else 0.75,
                matched_file=matched_file,
                keep_ambiguous=bool(params.keep_ambiguous),
                calibration=calibration.accumulator if calibration else None,
                states=states[0] if states else None,
            )
            data["reference_evidence"] = (
                states[0].describe(states[1], index) if states else None
            )
            if is_microarray:
                data["imputed_from_microarray"] = True
                data["imputed_vcf"] = str(effective_params.input)
            if (
                calibration is not None
                and data["match_rate"] >= data["minimum_match_rate"]
            ):
                projection.project(
                    calibration.reference,
                    effective_params,
                    genotypes.sample,
                    directory,
                    confident,
                    gvcf=states[2] if states else None,
                )
            if matched_file is not None and data["score_sum"] is not None:
                report("pgs", "Cross-checking matched calls with PLINK 2")
                data["plink2_crosscheck"] = pgs_plink.crosscheck(
                    matched_file, plink_work, data["score_sum"]
                )
            _finish_score(
                data, params, calibration, reference_problem, projection, outdir
            )
            results.append(data)
    if params.pgs_ids and params.scoring_file is None:
        result.details = {"scores": results}
        result.add_metrics(scores_total=len(results))
    else:
        result.details = results[0]
        result.add_metrics(
            **{
                key: results[0][key]
                for key in (
                    "score_sum",
                    "match_rate",
                    "variants_matched",
                    "variants_total",
                    "percentile",
                    "z_adjusted",
                )
            }
        )


def selected_pgs_ids(
    params: HealthPgsParams, *, strict: bool = True
) -> tuple[str, ...]:
    """Resolve Catalog PGS IDs from ``--trait``, ``--pgs-id``, or ``--pgs-ids``."""
    return pgs_reference.select_pgs_ids(
        pgs_id=params.pgs_id,
        pgs_ids=params.pgs_ids,
        trait=params.trait,
        strict=strict,
    )


def needs_calibration_reference(
    params: HealthPgsParams, *, will_refresh: bool = False
) -> bool | None:
    """Whether ``health pgs`` will load the HGDP+1KG calibration and ancestry references.

    Matches ``_calibration()``: calibration requires ``pgs_reference.BUILD`` and a
    scoring file whose SHA-256 appears in ``pgs_reference.SCORES`` (or a Catalog
    score whose ID is in ``pgs_reference.CALIBRATED_IDS`` when weights are absent
    or will be refreshed by an approved download run). An online-only custom
    scoring file returns None (unknown), so review can disclose the references
    without treating them as required in estimates. A cached online-only
    Catalog file falls back to its ID.
    """
    effective_build = params.build
    if effective_build is None:
        try:
            is_cfasta = is_cfasta_path(params.input)
            effective_build = _resolve_pgs_build(
                params,
                is_cfasta=is_cfasta,
                is_microarray=_is_microarray_raw(params.input),
            )
        except Exception:
            effective_build = "GRCh38"
    return pgs_reference.needs_calibration_reference_for(
        build=effective_build,
        scoring_file=params.scoring_file,
        pgs_id=params.pgs_id,
        pgs_ids=params.pgs_ids,
        trait=params.trait,
        outdir=params.outdir,
        input_path=params.input,
        will_refresh=will_refresh,
    )


def _scoring_files(params: HealthPgsParams, outdir: Path) -> list[pgs.ScoringFile]:
    build = params.build
    assert build is not None
    ids = selected_pgs_ids(params, strict=True)
    if not params.scoring_file and not ids:
        raise UsageError("Choose --trait, --pgs-id, --pgs-ids or --scoring-file.")
    warn("pgs_research_only", pgs.DISCLAIMER)
    report("pgs", "Reading scoring files")
    if params.scoring_file:
        scoring = pgs.ScoringFile(params.scoring_file, build)
        if score_id := scoring.metadata.get("pgs_id"):
            require_allowed_pgs_score(score_id)
        if license_header := scoring.metadata.get("license"):
            require_allowed_pgs_license_text(
                license_header,
                score_id=scoring.metadata.get("pgs_id") or params.scoring_file.name,
            )
        return [scoring]
    scorings = []
    for pgs_id in ids:
        require_allowed_pgs_score(pgs_id)
        if pgs_id not in pgs.CURATED.values():
            warn(
                "pgs_uncurated_score",
                "This PGS ID is not in the curated list; review its publication and licence.",
                **({"pgs_id": pgs_id} if len(ids) > 1 else {}),
            )
        reflib = pgs_reference.library_for(str(params.ref) if params.ref else None)
        ref_catalog = pgs_reference.catalog_folder(reflib)
        has_ref_pair = (ref_catalog / f"{pgs_id}_{build}.txt.gz").is_file() and (
            ref_catalog / f"{pgs_id}.json"
        ).is_file()
        catalog_dir = ref_catalog if has_ref_pair else outdir / "pgs_catalog"
        path = pgs.catalog_file(pgs_id, build, catalog_dir)
        scoring = pgs.ScoringFile(
            path, build, catalog_metadata=path.parent / f"{pgs_id}.json"
        )
        if scoring.metadata.get("pgs_id") != pgs_id:
            raise UsageError(
                "Downloaded scoring file does not match the requested PGS ID."
            )
        if license_header := scoring.metadata.get("license"):
            require_allowed_pgs_license_text(
                license_header,
                score_id=pgs_id,
                license_url=f"{pgs.CATALOG_ORIGIN}/score/{pgs_id}/",
            )
        scorings.append(scoring)
    return scorings


def _finish_score(
    data: dict[str, Any],
    params: HealthPgsParams,
    calibration: _Calibration | None,
    reference_problem: str | None,
    projection: _Projection,
    outdir: Path,
) -> None:
    if not params.scoring_file and pgs.author_license(data["license"]):
        warn(
            "pgs_license_restricted",
            f"{data['pgs_id']}'s authors set their own licence: {data['license']} "
            "Check that your use is allowed.",
            pgs_id=data["pgs_id"],
            license=data["license"],
        )
    if data["match_rate"] < data["minimum_match_rate"]:
        warn(
            "pgs_low_match",
            "Too few scoring variants matched; percentile refused.",
            match_rate=data["match_rate"],
            minimum=data["minimum_match_rate"],
        )
    _calibrate(data, calibration, reference_problem, projection)
    if data["match_counts"].get("unsupported"):
        warn(
            "pgs_unsupported_variants",
            "Non-autosomal, non-SNV or unresolved-allele rows are unmatched.",
            variants=data["match_counts"]["unsupported"],
        )
    if params.keep_ambiguous:
        warn(
            "pgs_ambiguous_strand_assumed",
            "Palindromic SNPs retained: correctness depends on independently verified forward-strand scoring alleles.",
        )
    elif data["match_counts"].get("strand_ambiguous"):
        warn(
            "pgs_ambiguous_variants",
            "A/T and C/G SNPs are unmatched because their strand is ambiguous.",
            variants=data["match_counts"]["strand_ambiguous"],
        )
    data["build"] = params.build
    result = current_result()
    stem = f"{input_stem(params.input)}_{data['pgs_id']}_pgs"
    output = outdir / f"{stem}.json"
    with atomic_output(output, retire_indexes=False) as staged:
        Path(staged).write_text(
            json.dumps(data, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    result.add_output(output, "pgs")
    table = outdir / f"{stem}.tsv"
    with atomic_output(table, retire_indexes=False) as staged:
        with open(staged, "w", newline="", encoding="utf-8") as stream:
            columns = [
                "pgs_id",
                "trait",
                "score_sum",
                "variants_matched",
                "variants_total",
                "match_rate",
                "percentile",
                "z_adjusted",
                "percentile_status",
                "confidence",
                "license",
                "citation",
                "disclaimer",
            ]
            writer = csv.DictWriter(
                stream,
                fieldnames=columns,
                delimiter="\t",
                extrasaction="ignore",
                lineterminator="\n",
            )
            writer.writeheader()
            writer.writerow(data)
    result.add_output(table, "pgs_table")
    human_output(pgs.DISCLAIMER)
    human_output(
        f"{data['pgs_id']} ({data['trait']}): sum={data['score_sum']}; matched {data['variants_matched']}/{data['variants_total']} ({data['match_rate']:.1%})."
    )
    if data["percentile"] is None:
        human_output(f"Percentile unavailable: {data['percentile_unavailable_reason']}")
    else:
        a = data["ancestry_calibration"]
        empirical = (
            f"; {a['empirical_percentile']:.0f}th percentile among the "
            f"{a['empirical_reference_samples']} most similar ({a['most_similar_population']}) reference samples"
            if a["empirical_percentile"] is not None
            else ""
        )
        human_output(
            f"Ancestry-adjusted percentile {data['percentile']:.0f} (Z {data['z_adjusted']:+.2f}, "
            f"95% interval for missing variants {a['percentile_interval'][0]:.0f}-"
            f"{a['percentile_interval'][1]:.0f}; confidence {data['confidence']}){empirical}. "
            "Relative to the HGDP+1KG "
            "reference, not an absolute risk."
        )
    human_output(f"Licence: {data['license']}\nCitation: {data['citation']}")


def _reference_evidence(
    params: HealthPgsParams,
    genotypes: pgs.Genotypes,
    reference: pgs.Reference | None,
    work: Path,
) -> tuple[pgs.EvidenceStates, str, str] | None:
    """The reference evidence for the scored sites, where it came from (the
    input itself when it is a gVCF, else the gVCF the caller published beside
    the input VCF, found through its result manifest) and the indexed
    single-sample gVCF read (reference_evidence.readable)."""
    if genotypes.is_gvcf:
        gvcf, origin = str(params.input), "input"
    else:
        found = evidence.companion(params.input)
        if found is None:
            return None
        gvcf, origin = found, "manifest"
    gvcf_read = evidence.readable(gvcf, genotypes.sample, work)
    if gvcf_read is None:
        warn(
            "pgs_reference_evidence_other_sample",
            "The gVCF beside the input holds another sample; it was not used.",
            reference_evidence=gvcf,
        )
        return None
    if origin == "manifest":
        current_result().add_input(gvcf, evidence.ROLE)
    if params.ref is None:
        warn(
            "pgs_reference_evidence_without_ref",
            "Without --ref, sites the gVCF calls callable reference but the "
            "VCF doesn't list can't be checked against the scoring alleles "
            "and stay missing.",
        )
    report("pgs", "Reading reference evidence (gVCF) at the scored sites")
    assert params.build is not None
    states = pgs.EvidenceStates(
        gvcf_read,
        genotypes.db,
        variant_confidence.thresholds_from(None),
        reference,
        build=params.build,
    )
    states.path = gvcf
    return states, origin, gvcf_read


class _Calibration:
    """A score's reference distributions and sample dosages."""

    def __init__(self, reference: pgs_reference.PgsReference, pgs_id: str) -> None:
        self.reference = reference
        self.pgs_id = pgs_id
        self.accumulator = reference.accumulator(pgs_id)


class _Projection:
    """Ancestry PCA for the sample, independent of the selected scores."""

    def __init__(self) -> None:
        self.done = False
        self.pcs: Any = None
        self.pca_sites = 0.0
        self.training_regions: Any = None
        self.problem: str | None = None
        self.evidence: dict[str, Any] | None = None

    def project(
        self,
        reference: pgs_reference.PgsReference,
        params: HealthPgsParams,
        sample: str,
        work: Path,
        confident: pgs.ConfidentBed | None,
        gvcf: str | None = None,
    ) -> None:
        """Project the sample onto the ancestry PCA. With ``gvcf`` (an
        indexed single-sample gVCF), a site the VCF lists no variant at is
        hom-ref only where the gVCF calls it callable reference."""
        if self.done:
            return
        self.done = True
        report("pgs", "Projecting the sample onto the ancestry PCA")
        from wgsextract_cli.commands.ancestry.admixture import (
            Genotypes,
            pca_projection,
            vcf_genotypes,
        )
        from wgsextract_cli.core import ancestry as core_ancestry
        from wgsextract_cli.core.raw.cfasta_ancestry import (
            extract_cfasta_admixture_dosages,
        )

        try:
            ancestry = ancestry_reference.load(
                ancestry_reference.library_for(str(params.ref) if params.ref else None),
                cancel=cancel_event(),
            )
            if ancestry_reference.SHA256 != reference.info["ancestry_reference_sha256"]:
                raise WGSExtractError(
                    "the ancestry reference isn't the one the PGS reference was built on"
                )
            if is_cfasta_path(params.input):
                import numpy as np

                order, dosages, rb, available = extract_cfasta_admixture_dosages(
                    str(params.input),
                    ancestry,
                    build_override="hg38",
                    confident=confident,
                )
                genotypes = Genotypes(
                    rows=ancestry.sites(rb).index[order],
                    likelihoods=core_ancestry.hard_call_likelihoods(
                        np.array(dosages, dtype=np.int64)
                    ),
                    build=rb,
                    method=(
                        "consensus FASTA calls "
                        f"(positions on {ancestry_reference.BUILDS[rb]})"
                    ),
                    sites_available=available,
                )
            else:
                genotypes = vcf_genotypes(
                    str(params.input),
                    ancestry,
                    work,
                    sample=sample,
                    build="hg38",
                    confident=confident,
                    evidence=gvcf,
                    reference_fasta=str(params.ref) if params.ref else None,
                    required_reference_ploidy=2,
                )
            self.evidence = genotypes.reference_evidence
            self.pcs, self.pca_sites = pca_projection(genotypes, ancestry)
            self.training_regions = reference.training_regions(
                ancestry.pca()["region"].astype(str)
            )
        except (DownloadRequired, OnlineOnlyError):
            raise
        except WGSExtractError as exc:
            self.problem = f"No ancestry projection of this input: {exc}"


def _calibration(
    scoring: pgs.ScoringFile, params: HealthPgsParams
) -> tuple[_Calibration | None, str | None]:
    """The calibration of this exact scoring file, when the reference has one,
    or why the reference couldn't be loaded."""
    if params.build is None:
        return None, None
    pgs_id = pgs_reference.calibrated_score_id(
        scoring.provenance()["sha256"], params.build
    )
    if pgs_id is None:
        return None, None
    try:
        reference = pgs_reference.load(
            pgs_reference.library_for(str(params.ref) if params.ref else None),
            cancel=cancel_event(),
        )
    except (DownloadRequired, OnlineOnlyError):
        raise
    except WGSExtractError as exc:
        return None, str(exc)
    return _Calibration(reference, pgs_id), None


# Catalog ancestry categories (development samples, else GWAS) that cover each
# reference region of the PCA.
_CATALOG_REGIONS = {
    "AFR": {"AFR"},
    "AMR": {"AMR"},
    "CSA": {"SAS", "ASN"},
    "EAS": {"EAS", "ASN"},
    "EUR": {"EUR"},
    "MID": {"GME"},
    "OCE": set(),
}


def _withhold(data: dict[str, Any], status: str, reason: str) -> None:
    data.update(percentile=None, percentile_status=status,
                percentile_unavailable_reason=reason)  # fmt: skip
    warn(
        "pgs_uncalibrated", f"No ancestry-adjusted percentile: {reason}", status=status
    )


def _calibrate(
    data: dict[str, Any],
    calibration: _Calibration | None,
    reference_problem: str | None,
    projection: _Projection,
) -> None:
    """Fill the percentile fields, or say why there is none."""
    data["z_adjusted"] = None
    data["ancestry_calibration"] = None
    if data["match_rate"] < data["minimum_match_rate"]:
        _withhold(data, "below_match_threshold",
                  "too few scoring variants matched.")  # fmt: skip
        return
    if reference_problem is not None:
        _withhold(data, "reference_unavailable",
                  f"the HGDP+1KG reference couldn't be loaded: {reference_problem}")  # fmt: skip
        return
    if calibration is None:
        _withhold(data, "reference_calibration_unavailable",
                  "no HGDP+1KG reference distribution for this scoring file "
                  f"(the reference covers the curated scores' {pgs_reference.BUILD} Catalog files).")  # fmt: skip
        return
    reference = calibration.reference
    a: dict[str, Any] = {
        "reference": f"pgs-ref-{reference.version}",
        "method": reference.info["method"],
        "pca_sites_fraction": projection.pca_sites,
        "pca_missing_site_states": None
        if projection.evidence is None
        else projection.evidence["missing_site_states"],
        "pcs": None if projection.pcs is None else [float(x) for x in projection.pcs],
    }
    data["ancestry_calibration"] = a
    if projection.pcs is None:
        _withhold(data, "ancestry_projection_unavailable", str(projection.problem))
        return
    if projection.pca_sites < pgs_reference.MIN_ANCESTRY_SITES:
        _withhold(data, "ancestry_projection_incomplete",
                  f"only {projection.pca_sites:.0%} of the ancestry PCA sites have a "
                  f"genotype (at least {pgs_reference.MIN_ANCESTRY_SITES:.0%} needed).")  # fmt: skip
        return
    a.update(pgs_reference.similarity(reference, projection.pcs))
    # Unmatched calibration rows at the mean of the most similar region.
    result = calibration.accumulator.result(a["most_similar_population"])
    a.update(
        calibrated_score=result.total,
        calibration_variants=result.matched + result.imputed,
        calibration_variants_matched=result.matched,
        calibration_variants_imputed=result.imputed,
        imputed_variance_share=result.imputed_share,
    )
    if result.imputed_share > pgs_reference.MAX_IMPUTED_VARIANCE:
        _withhold(data, "calibration_coverage_too_low",
                  f"{result.imputed_share:.1%} of the reference-scored variants' variance is "
                  "missing from this sample (at most "
                  f"{pgs_reference.MAX_IMPUTED_VARIANCE:.0%} allowed).")  # fmt: skip
        return
    if a["reference_similarity_p"] < pgs_reference.MIN_POPULATION_P:
        _withhold(data, "ancestry_outside_reference",
                  "the sample's ancestry PCs are outside the HGDP+1KG reference's range.")  # fmt: skip
        return
    a.update(pgs_reference.adjust(reference, calibration.pgs_id, result.total, projection.pcs,
                                  projection.training_regions, a["most_similar_population"]))  # fmt: skip
    a["imputation_error_sd"] = pgs_reference.imputation_sd(
        reference, calibration.pgs_id, result, projection.pcs,
        projection.training_regions, a["most_similar_population"])  # fmt: skip
    spread = 1.96 * a["imputation_error_sd"]
    a["percentile_interval"] = [
        round(pgs_reference.normal_percentile(a["z_norm2"] - spread), 1),
        round(pgs_reference.normal_percentile(a["z_norm2"] + spread), 1),
    ]
    if a["population_low_confidence"]:
        a.update(empirical_percentile=None, empirical_z=None)
    data.update(
        percentile=round(a["adjusted_percentile"], 1),
        z_adjusted=a["z_norm2"],
        percentile_status="calibrated",
        percentile_unavailable_reason=None,
        confidence="medium",
    )
    development = pgs_reference.DEVELOPMENT_ANCESTRY.get(calibration.pgs_id)
    region = a["most_similar_population"]
    if development is None:
        data["confidence"] = "low"
        warn(
            "pgs_ancestry_unknown",
            "The ancestry the score was developed in is unknown, so it may "
            "predict less well for this sample.",
            most_similar_population=region,
        )
    elif not development & _CATALOG_REGIONS.get(region, set()):
        data["confidence"] = "low"
        warn(
            "pgs_ancestry_mismatch",
            "The score was developed in other ancestries than the reference "
            f"population this sample is most similar to ({region}); it may "
            "predict less well.",
            development=", ".join(sorted(development)),
            most_similar_population=region,
        )
