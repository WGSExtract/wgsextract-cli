"""``consensus cfasta`` and ``consensus to-gvcf``: consensus FASTA (.cfa) commands."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.consensus import (
    ConsensusCfastaParams,
    ConsensusToGvcfParams,
)
from wgsextract_cli.commands.consensus.apply import (
    _reference_lengths,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.command_messages.consensus import (
    LOG_MESSAGES as CONSENSUS_LOG,
)
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.raw._io import (
    parse_region_spec,
    resolve_ref_for_cfa,
)
from wgsextract_cli.core.raw.fasta_to_gvcf import consensus_fasta_to_gvcf
from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import (
    WGSExtractError,
    get_resource_threads,
    popen,
    run_command,
)
from wgsextract_cli.core.variant_confidence_header import detect_caller
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    check_vcf_build,
    ensure_vcf_prepared,
    indexed_vcf_publication,
    match_chromosome_name,
    verify_paths_exist,
)
from wgsextract_cli.core.variant_sample import indexed_vcf_copy
from wgsextract_cli.core.vcf_input import is_gvcf
from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

if TYPE_CHECKING:
    from wgsextract_cli.core.reference_evidence import Provenance


def _strip_raw_suffixes(path: str | Path) -> str:
    """Strip common gVCF/VCF/cfa extensions cleanly for output naming."""
    name = Path(path).name
    for ext in (
        ".g.vcf.gz",
        ".g.vcf.bgz",
        ".gvcf.gz",
        ".gvcf.bgz",
        ".g.vcf",
        ".gvcf",
        ".cfa.gz",
        ".cfa.bgz",
        ".cfa",
        ".bfa.gz",
        ".bfa.bgz",
        ".bfa",
        ".hfna.gz",
        ".hfna.bgz",
        ".hfna",
    ):
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return input_stem(path)


def _infer_reference_code(ref_path: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    return input_stem(ref_path)


def _prepare_variant_input(input_vcf: str, staging_dir: Path, threads: str) -> str:
    """Prepare VCF/gVCF/BCF input without mutating the user's input folder.

    ``ensure_vcf_prepared`` uses ``tabix -p vcf`` which cannot index binary BCF.
    For ``.bcf``, reuse an existing up-to-date ``.csi`` index, or write a
    CSI-indexed BCF copy inside a dedicated staging subdirectory via ``bcftools view``.
    """
    if not input_vcf.lower().endswith(".bcf"):
        return ensure_vcf_prepared(input_vcf)
    src = Path(input_vcf)
    csi = Path(f"{input_vcf}.csi")
    if csi.is_file() and csi.stat().st_mtime >= src.stat().st_mtime:
        return input_vcf
    bcf_dir = staging_dir / "_input_bcf"
    bcf_dir.mkdir(exist_ok=True)
    staged_bcf = bcf_dir / src.name
    run_command(
        [
            "bcftools",
            "view",
            "--threads",
            threads,
            "-Ob",
            "--write-index",
            "-o",
            str(staged_bcf),
            input_vcf,
        ],
        capture_output=True,
    )
    return str(staged_bcf)


@contextlib.contextmanager
def _bgzip_text_writer(dest: Path, threads: str) -> Iterator[IO[str]]:
    """Stream UTF-8 LF text into ``bgzip`` and always reap the child before closing."""
    with dest.open("wb") as raw_out, tempfile.TemporaryFile() as bgzip_err:
        proc = popen(
            ["bgzip", "--threads", threads, "-c"],
            stdin=subprocess.PIPE,
            stdout=raw_out,
            stderr=bgzip_err,
        )
        assert proc.stdin is not None
        wrapper = io.TextIOWrapper(proc.stdin, encoding="utf-8", newline="\n")
        failed_in_body = False
        try:
            yield wrapper
        except BaseException:
            failed_in_body = True
            raise
        finally:
            try:
                wrapper.close()
            except BrokenPipeError:
                pass
            finally:
                rc = proc.wait()
        if not failed_in_body and rc != 0:
            bgzip_err.seek(0)
            raise WGSExtractError(
                "bgzip compression failed: "
                + bgzip_err.read().decode(errors="replace").strip()[-1000:]
            )


def _resolve_raw_region(region: str, lengths: dict[str, int]) -> str:
    """Validate and normalize ``--region`` against reference contigs (colon-safe)."""
    raw_chrom, start1, end1 = parse_region_spec(region, known_contigs=set(lengths))
    matched = match_chromosome_name(raw_chrom, lengths)
    if not matched:
        raise WGSExtractError(
            f"Region contig '{raw_chrom}' is not in the reference FASTA."
        )
    contig_len = lengths[matched]
    if start1 > contig_len:
        raise WGSExtractError(
            f"Region start {start1} exceeds length of '{matched}' ({contig_len} bp)."
        )
    if end1 is not None:
        clamped_end = min(end1, contig_len)
        return f"{matched}:{start1}-{clamped_end}"
    if start1 > 1:
        return f"{matched}:{start1}-{contig_len}"
    return matched


def _file_record_matches(entry: object, target: Path, expected: Any) -> bool:
    """True when manifest file record ``entry`` matches ``target``'s current
    resolved path, size, mtime, and fingerprint (rejecting missing fields)."""
    if not isinstance(entry, dict):
        return False
    raw_path = entry.get("path")
    if not isinstance(raw_path, str):
        return False
    try:
        if str(Path(raw_path).resolve()) != str(target.resolve()):
            return False
    except OSError:
        return False
    size = entry.get("size_bytes")
    mtime = entry.get("mtime")
    fp = entry.get("fingerprint")
    if not isinstance(size, int) or not isinstance(mtime, str) or fp is None:
        return False
    return bool(
        size == expected.size_bytes
        and mtime == expected.mtime
        and fp == expected.fingerprint
    )


def _reference_record_matches(entry: object, target: Path, expected_fp: str) -> bool:
    """True when manifest ``provenance.reference`` matches ``target``'s
    resolved path and fingerprint."""
    if not isinstance(entry, dict):
        return False
    raw_path = entry.get("path")
    fp = entry.get("fingerprint")
    if not isinstance(raw_path, str) or not isinstance(fp, str):
        return False
    try:
        if str(Path(raw_path).resolve()) != str(target.resolve()):
            return False
    except OSError:
        return False
    return fp == expected_fp


def _manifest_lists_artifact(outputs: list[object], target_resolved: str) -> bool:
    """True when any output entry in ``outputs`` points to ``target_resolved``."""
    for entry in outputs:
        if not isinstance(entry, dict):
            continue
        raw_path = entry.get("path")
        if not isinstance(raw_path, str):
            continue
        try:
            if str(Path(raw_path).resolve()) == target_resolved:
                return True
        except OSError:
            continue
    return False


def _manifest_status_for_source(
    artifact: Path,
    source: Path,
    *,
    ref: Path | None = None,
    sample: str | None = None,
    require_whole_genome_uncalled_n: bool = False,
) -> str:
    """Return ``"match"``, ``"mismatch"``, or ``"untracked"`` for ``artifact``.

    - ``"match"``: a successful manifest in ``manifests/`` records ``artifact``
      (matching path, size, mtime, fingerprint), ``source``, and (when given)
      ``provenance.reference`` for ``ref``.
    - ``"untracked"``: paths are within ``read_scope`` and no manifest in
      ``manifests/`` records ``artifact`` as an output.
    - ``"mismatch"``: paths fall outside ``read_scope``, cannot be fingerprinted,
      or at least one manifest records ``artifact`` without matching ``source``/``ref``.
    """
    import json

    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import MANIFEST_SUFFIX, MANIFESTS_DIR

    if not read_scope.may_follow(artifact) or not read_scope.may_follow(source):
        return "mismatch"
    if ref is not None and not read_scope.may_follow(ref):
        return "mismatch"
    manifests_dir = artifact.parent / MANIFESTS_DIR
    if not read_scope.may_follow(manifests_dir):
        return "mismatch"
    if not manifests_dir.is_dir():
        return "untracked"
    try:
        target_resolved = str(artifact.resolve())
        art_desc = FileRecord.describe(artifact, role="output")
        src_desc = FileRecord.describe(source, role="input")
        ref_desc = FileRecord.describe(ref, role="reference") if ref else None
    except OSError:
        return "mismatch"
    if (
        not art_desc.exists
        or art_desc.fingerprint is None
        or not src_desc.exists
        or src_desc.fingerprint is None
        or (
            ref_desc is not None
            and (not ref_desc.exists or ref_desc.fingerprint is None)
        )
    ):
        return "mismatch"
    candidates: list[tuple[float, Path]] = []
    for manifest in manifests_dir.glob(f"*{MANIFEST_SUFFIX}"):
        if not read_scope.may_follow(manifest):
            continue
        try:
            mtime = manifest.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, manifest))
    candidates.sort(key=lambda item: item[0], reverse=True)
    tracked = False
    for _, manifest in candidates:
        try:
            doc = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        outputs = doc.get("outputs")
        if isinstance(outputs, list) and _manifest_lists_artifact(
            outputs, target_resolved
        ):
            tracked = True
        if doc.get("status") != "ok":
            continue
        inputs = doc.get("inputs")
        if not isinstance(outputs, list) or not isinstance(inputs, list):
            continue
        if not any(_file_record_matches(o, artifact, art_desc) for o in outputs):
            continue
        if not any(_file_record_matches(i, source, src_desc) for i in inputs):
            continue
        if sample is not None:
            metrics = doc.get("metrics")
            if (
                not isinstance(metrics, dict)
                or metrics.get("vcf_sample", metrics.get("sample")) != sample
            ):
                continue
        if (
            ref is not None
            and ref_desc is not None
            and ref_desc.fingerprint is not None
        ):
            provenance = doc.get("provenance")
            ref_entry = (
                provenance.get("reference") if isinstance(provenance, dict) else None
            )
            if not _reference_record_matches(ref_entry, ref, ref_desc.fingerprint):
                continue
        if require_whole_genome_uncalled_n:
            provenance = doc.get("provenance")
            params_doc = (
                provenance.get("params") if isinstance(provenance, dict) else None
            )
            if isinstance(params_doc, dict):
                if params_doc.get("region"):
                    continue
                if params_doc.get("uncalled") not in (None, "n"):
                    continue
        return "match"
    return "mismatch" if tracked else "untracked"


def _manifest_matches_source(
    artifact: Path, source: Path, *, ref: Path | None = None
) -> bool:
    """True when ``artifact`` has a successful result manifest in its
    ``manifests/`` folder whose recorded output matches ``artifact``, whose
    recorded inputs match ``source``, and (when ``ref`` is given) whose
    ``provenance.reference`` matches ``ref``'s path and fingerprint."""
    return _manifest_status_for_source(artifact, source, ref=ref) == "match"


_MIN_DELLY_CNV_SPAN_BP = 50_000


def _region_supports_delly_cnv(ref: str, region: str | None) -> bool:
    """True when the reference (or requested region) spans enough bases for
    Delly's 10 kb CNV windowing (rejecting tiny synthetic/regional slices)."""
    lengths = _reference_lengths(ref)
    req = (region or "").strip()
    if not req:
        return sum(lengths.values()) >= _MIN_DELLY_CNV_SPAN_BP
    total = 0
    for item in (part.strip() for part in req.split(",") if part.strip()):
        try:
            raw_chrom, start1, end1 = parse_region_spec(
                item, known_contigs=set(lengths)
            )
        except WGSExtractError:
            return True
        matched = match_chromosome_name(raw_chrom, lengths)
        if not matched:
            return True
        contig_len = lengths[matched]
        span_end = min(end1, contig_len) if end1 is not None else contig_len
        if span_end >= start1:
            total += span_end - start1 + 1
    return total >= _MIN_DELLY_CNV_SPAN_BP


def _header_provenance(header: str) -> Provenance | None:
    from wgsextract_cli.core.reference_evidence import parse_provenance

    return next(
        (p for line in header.splitlines() if (p := parse_provenance(line))), None
    )


def _cached_gvcf_valid(
    candidate: Path,
    params: ConsensusCfastaParams,
    ref: str,
    outdir: str | None = None,
) -> bool:
    """True only when ``candidate`` is a valid, up-to-date gVCF with a matching
    manifest for ``params.input`` and ``ref`` whose provenance covers
    ``params.region`` (whole-genome or normalized exact match) and matches the
    current effective sex/ploidy policy."""
    from wgsextract_cli.core import read_scope

    if not read_scope.may_follow(candidate):
        return False
    if not candidate.is_file() or candidate.stat().st_size <= 0:
        return False
    source = Path(params.input)
    if source.is_file() and int(candidate.stat().st_mtime) < int(
        source.stat().st_mtime
    ):
        return False
    if not _manifest_matches_source(candidate, source, ref=Path(ref)):
        return False
    try:
        header = run_command(
            ["bcftools", "view", "-h", str(candidate)], capture_output=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    provenance = _header_provenance(header)
    if provenance is None:
        return False
    lengths = _reference_lengths(ref)
    try:
        check_vcf_build(str(candidate), lengths, "--ref")
    except WGSExtractError:
        return False
    from wgsextract_cli.core.sample_ploidy import (
        ploidy_args as resolve_ploidy_args,
    )
    from wgsextract_cli.core.sample_ploidy import (
        sex_dependent_ploidy,
    )

    try:
        ref_lib = ReferenceLibrary(
            ref, None, skip_full_search=True, input_path=str(source)
        )
        p_args = resolve_ploidy_args(None, None, ref_lib)
    except (OSError, subprocess.SubprocessError, WGSExtractError):
        return False
    expected_ploidy = " ".join(p_args[1:2]) if p_args else ""
    if "--ploidy-file" in p_args:
        ploidy_path = Path(expected_ploidy)
        try:
            if int(candidate.stat().st_mtime) < int(ploidy_path.stat().st_mtime):
                return False
        except OSError:
            return False
        expected_ploidy = ploidy_path.name
    if provenance.ploidy != expected_ploidy:
        return False
    sex_dependent = sex_dependent_ploidy(
        list(p_args), params.region, contigs=set(lengths)
    )
    expected_sex = ""
    if sex_dependent or provenance.sex:
        from wgsextract_cli.core.alignment.metrics import sample_sex_evidence

        try:
            effective_sex, _, _ = sample_sex_evidence(
                str(source), outdir or str(candidate.parent), reference=ref
            )
        except (OSError, subprocess.SubprocessError, WGSExtractError):
            return False
        expected_sex = {"Male": "M", "Female": "F"}.get(effective_sex, "")
        if expected_sex != provenance.sex:
            return False
    if "--ploidy-file" in p_args:
        from wgsextract_cli.core.reference_evidence import (
            ploidy_definitions,
            ploidy_zero,
        )

        expected_zero = ploidy_zero(ploidy_definitions(p_args), expected_sex, lengths)
        if not provenance.region and provenance.ploidy_zero != expected_zero:
            return False
    cached_region = (provenance.region or "").strip()
    requested_region = (params.region or "").strip()
    # A whole-genome gVCF (cached_region == "") covers any requested region;
    # a partial-region gVCF may only be reused for the same normalized region.
    if cached_region:
        if not requested_region:
            return False
        try:
            norm_cached = _resolve_raw_region(cached_region, lengths)
            norm_req = _resolve_raw_region(requested_region, lengths)
        except WGSExtractError:
            return False
        if norm_cached != norm_req:
            return False
    return True


def _call_gvcf(params: ConsensusCfastaParams, ref: str, outdir: str) -> str:
    """The BAM/CRAM's SNP+InDel+CNV gVCF, reused if a validated one is already
    present in ``outdir`` or beside ``params.input``, else created with
    ``call all --types snp,indel,cnv --reference-evidence gvcf --merge``
    (falling back to SNP+InDel gVCF only when ``delly`` is unavailable or the
    target span is too small for Delly's CNV windowing)."""
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.api._specs.call_variants import CallAllParams, VcfSnpParams
    from wgsextract_cli.commands.call.all import run_call
    from wgsextract_cli.commands.call.bcftools import run_small_variants
    from wgsextract_cli.commands.vcf._naming import vcf_output_name
    from wgsextract_cli.core.dependencies import get_tool_path

    expected_name = vcf_output_name(params.input, ("snp", "indel", "cnv"), gvcf=True)
    for folder in dict.fromkeys((Path(outdir), Path(params.input).parent)):
        candidate = folder / expected_name
        if _cached_gvcf_valid(candidate, params, ref, outdir):
            logging.info(
                f"Reusing existing SNP/InDel/CNV gVCF {candidate.name} for cFASTA."
            )
            current_result().add_input(candidate, "reference_evidence")
            return str(candidate)

    logging.info(
        CONSENSUS_LOG["consensus_cfasta_calling_gvcf"].format(input=params.input)
    )
    if not get_tool_path("delly"):
        logging.warning(
            "delly is not available on this computer; calling a SNP+InDel gVCF "
            "without CNVs for cFASTA."
        )
    elif not _region_supports_delly_cnv(ref, params.region):
        logging.warning(
            "Target span is too small for delly CNV calling; calling a "
            "SNP+InDel gVCF without CNVs for cFASTA."
        )
    else:
        with tempfile.TemporaryDirectory(
            dir=outdir, prefix=".wgse_cfasta_gvcf_", ignore_cleanup_errors=True
        ) as call_staging:
            given_call: dict[str, Any] = {
                "input": params.input,
                "ref": Path(ref),
                "outdir": Path(call_staging),
                "threads": params.threads,
                "region": params.region,
                "types": "snp,indel,cnv",
                "reference_evidence": "gvcf",
                "merge": True,
            }
            res = current_result()
            prior_outputs = len(res.outputs)
            run_call(with_config_defaults(CallAllParams(**given_call), keep=given_call))
            staged_gvcf: Path | None = None
            for record in reversed(res.outputs[prior_outputs:]):
                if record.role in ("merged_variants", "reference_evidence"):
                    staged_gvcf = Path(record.path)
                    break
            if staged_gvcf is None or not staged_gvcf.is_file():
                raise WGSExtractError("Calling the SNP/InDel/CNV gVCF wrote no file.")
            dest_gvcf = Path(outdir) / staged_gvcf.name
            outputs, obsolete = indexed_vcf_publication(staged_gvcf, dest_gvcf)
            publish_output_set(outputs, retire=obsolete, checkpoint=checkpoint)
            del res.outputs[prior_outputs:]
            res.add_output(dest_gvcf, "merged_variants", kind="vcf")
            return str(dest_gvcf)
    given: dict[str, Any] = {
        "input": params.input,
        "ref": Path(ref),
        "outdir": Path(outdir),
        "threads": params.threads,
        "region": params.region,
        "reference_evidence": "gvcf",
    }
    run_small_variants(
        with_config_defaults(VcfSnpParams(**given), keep=given), variants=False
    )
    for record in reversed(current_result().outputs):
        if record.role == "reference_evidence":
            return record.path
    raise WGSExtractError("Calling the gVCF wrote no file.")


def run_to_fasta(params: ConsensusCfastaParams) -> None:
    from wgsextract_cli.core.input_kinds import input_kind

    tools = ["bcftools", "samtools", "bgzip", "tabix"]
    verify_dependencies(tools)
    log_dependency_info(tools)

    input_vcf = os.fspath(params.input)
    verify_paths_exist({"--input": input_vcf})
    mask = os.fspath(params.mask) if params.mask else None
    if mask:
        verify_paths_exist({"--mask": mask})

    threads = get_resource_threads(params.threads)
    outdir = os.fspath(params.outdir or absolute_path(input_vcf).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)

    called_from_alignment = input_kind(input_vcf) == "alignment"
    input_header = get_bam_header(input_vcf) if called_from_alignment else None
    input_md5 = (
        calculate_bam_md5(input_vcf, header=input_header)
        if input_header is not None
        else None
    )
    ref = ReferenceLibrary(
        params.ref, input_md5, input_path=input_vcf, header=input_header
    ).fasta
    if not ref or not Path(ref).is_file():
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(
            "consensus FASTA generation",
            input_path=input_vcf,
            header=input_header,
            signature=input_md5,
            ref=params.ref,
        )
    verify_paths_exist({"--ref": ref})

    # A BAM/CRAM: call its gVCF first, then convert that, in one run.
    stem = _strip_raw_suffixes(input_vcf)
    if called_from_alignment:
        if params.output is not None:
            # Checked against the alignment itself: the check below sees
            # only the gVCF.
            single_output_path(input_vcf, params.output, outdir, "")
        input_vcf = _call_gvcf(params, ref, outdir)

    binary = params.binary
    compress = params.compress
    if params.output is not None:
        out_name = os.fspath(params.output).lower()
        if out_name.endswith((".bfa", ".bfa.gz", ".bfa.bgz")):
            binary = True
            compress = out_name.endswith((".gz", ".bgz"))
        elif out_name.endswith((".gz", ".bgz")):
            compress = True
        elif out_name.endswith((".cfa", ".fa", ".fna", ".fasta")):
            compress = False
    if binary:
        default_name = f"{stem}.bfa"
        compress = False
    else:
        default_name = f"{stem}.cfa.gz" if compress else f"{stem}.cfa"
    out_path = Path(single_output_path(input_vcf, params.output, outdir, default_name))
    out_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.TemporaryDirectory(
            dir=out_path.parent, prefix=".wgse_publish_", ignore_cleanup_errors=True
        ) as staging:
            staging_dir = Path(staging)
            prepared_vcf = _prepare_variant_input(input_vcf, staging_dir, threads)
            samples = list_samples(prepared_vcf)
            used_sample = samples[
                vcf_sample_index(samples, params.sample, path=input_vcf)
            ]
            if len(samples) > 1:
                work = staging_dir / "selected"
                work.mkdir()
                prepared_vcf = indexed_vcf_copy(prepared_vcf, work, used_sample)

            gvcf = is_gvcf(prepared_vcf)
            uncalled = params.uncalled
            if uncalled == "auto":
                uncalled = "n" if gvcf else "ref"
                logging.info(
                    "Uncalled positions will be %s (%s).",
                    "marked unread ('N')"
                    if uncalled == "n"
                    else "left as the reference base",
                    "gVCF input" if uncalled == "n" else "variant-only VCF input",
                )

            lengths = _reference_lengths(ref)
            check_vcf_build(prepared_vcf, lengths, "--ref")
            region = (
                _resolve_raw_region(params.region, lengths) if params.region else None
            )
            ref_code = _infer_reference_code(ref, params.reference_code)

            if called_from_alignment:
                detected_caller = "bcftools"
            else:
                vcf_header = run_command(
                    ["bcftools", "view", "-h", prepared_vcf], capture_output=True
                ).stdout
                detected_caller = detect_caller(vcf_header.splitlines())
            provenance_meta: dict[str, str] = {
                "source": Path(params.input).name,
                "uncalled": uncalled,
            }
            if called_from_alignment:
                from wgsextract_cli.core.alignment.info_cache import cached_info

                try:
                    info_entry = cached_info(str(params.input), outdir, key="metrics")
                    cached_metrics = (
                        info_entry.get("metrics")
                        if isinstance(info_entry, dict)
                        else None
                    ) or {}
                    if isinstance(cached_metrics.get("ard_mapped"), (int, float)):
                        provenance_meta["ard"] = (
                            f"{float(cached_metrics['ard_mapped']):.1f}x"
                        )
                    if isinstance(cached_metrics.get("gbases_mapped"), (int, float)):
                        provenance_meta["gbases"] = (
                            f"{float(cached_metrics['gbases_mapped']):.2f}"
                        )
                except (OSError, ValueError, TypeError):
                    pass
            if detected_caller and detected_caller != "unknown":
                provenance_meta["caller"] = detected_caller
            if params.min_dp > 0:
                provenance_meta["min_dp"] = str(params.min_dp)
            if params.min_gq > 0:
                provenance_meta["min_gq"] = str(params.min_gq)
            if params.include_filtered:
                provenance_meta["include_filtered"] = "true"

            effective_sex: str | None = None
            if called_from_alignment:
                from wgsextract_cli.core.alignment.metrics import (
                    sample_sex_evidence,
                )

                try:
                    effective_sex, _, _ = sample_sex_evidence(
                        str(params.input), outdir, reference=ref
                    )
                except (OSError, subprocess.SubprocessError, WGSExtractError):
                    effective_sex = None
            else:
                prov = _header_provenance(vcf_header)
                if prov and prov.sex == "F":
                    effective_sex = "Female"
                elif prov and prov.sex == "M":
                    effective_sex = "Male"

            omit_contigs: set[str] = set()
            if not region and effective_sex == "Female":
                from wgsextract_cli.core.y_contigs import primary_y

                y_chrom = primary_y(list(lengths))
                if y_chrom:
                    omit_contigs.add(y_chrom)

            logging.info(
                CONSENSUS_LOG["consensus_cfasta_writing"].format(output=out_path)
                + (f" (region {region})" if region else "")
            )
            staged_fasta = staging_dir / out_path.name
            if binary:
                from wgsextract_cli.core.raw.bfa import BfaWriter

                with staged_fasta.open("wb") as raw_out, BfaWriter(raw_out) as bfa_out:
                    stats = gvcf_to_consensus_fasta(
                        prepared_vcf,
                        ref,
                        bfa_out,
                        sample_label=used_sample,
                        reference_code=ref_code,
                        region=region,
                        uncalled=uncalled,
                        include_filtered=params.include_filtered,
                        min_dp=params.min_dp,
                        min_gq=params.min_gq,
                        mask_bed=mask,
                        metadata=provenance_meta,
                        omit_contigs=omit_contigs,
                        sample_sex=effective_sex,
                    )
                outputs = {staged_fasta: out_path}
            elif compress:
                with _bgzip_text_writer(staged_fasta, threads) as text_out:
                    stats = gvcf_to_consensus_fasta(
                        prepared_vcf,
                        ref,
                        text_out,
                        sample_label=used_sample,
                        reference_code=ref_code,
                        region=region,
                        uncalled=uncalled,
                        include_filtered=params.include_filtered,
                        min_dp=params.min_dp,
                        min_gq=params.min_gq,
                        mask_bed=mask,
                        metadata=provenance_meta,
                        omit_contigs=omit_contigs,
                        sample_sex=effective_sex,
                    )
                run_command(
                    ["samtools", "faidx", str(staged_fasta)], capture_output=True
                )
                outputs = {
                    Path(f"{staged_fasta}.fai"): Path(f"{out_path}.fai"),
                    Path(f"{staged_fasta}.gzi"): Path(f"{out_path}.gzi"),
                    staged_fasta: out_path,
                }
            else:
                with staged_fasta.open("w", encoding="utf-8", newline="\n") as text_out:
                    stats = gvcf_to_consensus_fasta(
                        prepared_vcf,
                        ref,
                        text_out,
                        sample_label=used_sample,
                        reference_code=ref_code,
                        region=region,
                        uncalled=uncalled,
                        include_filtered=params.include_filtered,
                        min_dp=params.min_dp,
                        min_gq=params.min_gq,
                        mask_bed=mask,
                        metadata=provenance_meta,
                        omit_contigs=omit_contigs,
                        sample_sex=effective_sex,
                    )
                run_command(
                    ["samtools", "faidx", str(staged_fasta)], capture_output=True
                )
                outputs = {
                    Path(f"{staged_fasta}.fai"): Path(f"{out_path}.fai"),
                    staged_fasta: out_path,
                }
            publish_output_set(outputs, checkpoint=checkpoint)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as exc:
        raise WGSExtractError(f"Consensus FASTA generation failed: {exc}") from exc

    result = current_result()
    result.set_reference(ref)
    result.add_output(out_path, "consensus_fasta")
    if not called_from_alignment:
        result.add_metrics(vcf_multisample=len(samples) > 1)
    result.add_metrics(
        sample=used_sample,
        reference_code=ref_code,
        uncalled=uncalled,
        compressed=compress,
        **stats.to_metrics(),
    )
    human_output(
        f"Consensus FASTA written: {out_path}\n"
        f"  Contigs: {stats.contigs_written:,} reference, "
        f"{stats.insertion_contigs:,} insertion\n"
        f"  Bases: {stats.total_ref_bases:,} total | "
        f"{stats.called_ref_bases:,} ref | "
        f"{stats.called_het_snvs:,} het SNV | "
        f"{stats.called_hom_alt_snvs:,} hom-alt SNV | "
        f"{stats.called_het_del_bases:,} het-del | "
        f"{stats.called_hom_del_bases:,} hom-del | "
        f"{stats.unread_bases:,} unread (N) | "
        f"{stats.ref_n_bases:,} ref-N\n"
    )


def run_from_fasta(params: ConsensusToGvcfParams) -> None:
    tools = ["samtools", "bgzip", "tabix"]
    verify_dependencies(tools)
    log_dependency_info(tools)

    input_fasta = os.fspath(params.input)
    verify_paths_exist({"--input": input_fasta})

    threads = get_resource_threads(params.threads)
    outdir = os.fspath(params.outdir or absolute_path(input_fasta).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)

    ref = resolve_ref_for_cfa(params.ref, input_fasta)
    if not ref or not Path(ref).is_file():
        from wgsextract_cli.core.ref_library.needs import missing_reference_error

        raise missing_reference_error(
            "converting consensus FASTA to gVCF", input_path=input_fasta, ref=params.ref
        )
    verify_paths_exist({"--ref": ref})

    stem = _strip_raw_suffixes(input_fasta)
    out_path = Path(
        single_output_path(input_fasta, params.output, outdir, f"{stem}.g.vcf.gz")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    haploid_set = (
        {item.strip() for item in params.haploid_contigs.split(",") if item.strip()}
        if params.haploid_contigs
        else None
    )

    logging.info(CONSENSUS_LOG["consensus_to_gvcf_writing"].format(output=out_path))
    try:
        with tempfile.TemporaryDirectory(
            dir=out_path.parent, prefix=".wgse_publish_", ignore_cleanup_errors=True
        ) as staging:
            staged_vcf = Path(staging, out_path.name)
            with _bgzip_text_writer(staged_vcf, threads) as text_out:
                stats = consensus_fasta_to_gvcf(
                    input_fasta,
                    ref,
                    text_out,
                    sample=params.sample,
                    region=params.region,
                    haploid_contigs=haploid_set,
                    emit_nocall_blocks=params.emit_nocall_blocks,
                    verify_md5=params.verify_md5,
                )
            run_command(["tabix", "-p", "vcf", str(staged_vcf)], capture_output=True)
            outputs, obsolete = indexed_vcf_publication(staged_vcf, out_path)
            publish_output_set(outputs, retire=obsolete, checkpoint=checkpoint)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as exc:
        raise WGSExtractError(
            f"Consensus FASTA to gVCF conversion failed: {exc}"
        ) from exc

    result = current_result()
    result.set_reference(ref)
    result.add_output(out_path, "gvcf", kind="vcf")
    result.add_metrics(
        emit_nocall_blocks=params.emit_nocall_blocks,
        verify_md5=params.verify_md5,
        **stats.to_metrics(),
    )
    human_output(
        f"gVCF written from consensus FASTA: {out_path}\n"
        f"  Contigs: {stats.contigs_processed:,} | "
        f"Ref blocks: {stats.ref_blocks_written:,} | "
        f"Variants: {stats.variant_records_written:,} "
        f"(SNVs: {stats.snv_records:,}, deletions: {stats.deletion_records:,}, "
        f"insertions: {stats.insertion_records:,}, complex: {stats.complex_records:,})\n"
    )


cmd_to_fasta = cli_handler(ConsensusCfastaParams, run_to_fasta)
cmd_from_fasta = cli_handler(ConsensusToGvcfParams, run_from_fasta)
