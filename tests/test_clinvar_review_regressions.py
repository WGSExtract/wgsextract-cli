"""Observable regressions from the ClinVar Copilot review round."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.prepared_data import cacheable_tool
from tests.test_clinvar_matching import SEQ, annotate, records, report, vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import (
    BGZF_EOF,
    bgzf_block,
    bgzip_index_fast,
    shared_basetemp_cache,
)
from wgsextract_cli.api.annotate import (
    AnnotateCaddParams,
    AnnotateChainParams,
    cadd,
    chain,
)
from wgsextract_cli.core import clinical_evidence, process_registry, variant_table
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]
MNV = "11 VCVmnv CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1"
PARTS = ["11 . C A 99 PASS . GT:PS 0|1:11", "12 . C A 99 PASS . GT:PS 0|1:11"]
_BGZF_CHUNK = 65_280


def _resolve_tool_exe(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _resolve_cmd_exe(exe: str) -> Path | None:
    located = (
        exe if os.sep in exe or (os.altsep and os.altsep in exe) else shutil.which(exe)
    )
    if not located:
        return None
    try:
        return Path(located).resolve()
    except OSError:
        return None


@pytest.fixture(autouse=True)
def _fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard ``install_fast_htslib_queries`` with pre-resolved paths, ``--version``
    and non-htslib bypass, in-process ``bgzip -c <file>``, and ``pid <= 0`` filtering."""
    bcftools_exe = _resolve_tool_exe("bcftools")
    tabix_exe = _resolve_tool_exe("tabix")
    bgzip_exe = _resolve_tool_exe("bgzip")
    htslib_exes = {exe for exe in (bcftools_exe, tabix_exe) if exe is not None}
    if not htslib_exes and bgzip_exe is None:
        return

    orig_spawn = process_registry.ProcessRegistry.spawn
    real_terminate_trees = process_registry.terminate_trees
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _safe_terminate_trees(processes: Any) -> None:
        real = [p for p in processes if getattr(p, "pid", 0) > 0]
        if real:
            real_terminate_trees(real)

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Any,
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not kwargs.get("shell") and isinstance(cmd, (list, tuple)) and len(cmd) >= 2:
            cmd_list = [str(part) for part in cmd]
            exe = cmd_list[0]
            if kwargs.get("env") is not None and not os.path.isabs(exe):
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            args = cmd_list[1:]
            if args != ["--version"]:
                resolved = _resolve_cmd_exe(exe)
                if resolved is not None:
                    cwd = kwargs.get("cwd")
                    stdin = kwargs.get("stdin")
                    same_cwd = (
                        cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
                    )
                    if (
                        same_cwd
                        and stdin in (None, subprocess.DEVNULL)
                        and bgzip_exe is not None
                        and resolved == bgzip_exe
                        and len(args) == 2
                        and args[0] == "-c"
                        and args[1] != "-"
                        and Path(args[1]).is_file()
                        and hasattr(kwargs.get("stdout"), "write")
                        and not kwargs.get("text")
                        and not kwargs.get("encoding")
                    ):
                        try:
                            raw = Path(args[1]).read_bytes()
                        except OSError:
                            return orig_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        stdout_target = kwargs["stdout"]
                        for off in range(0, len(raw), _BGZF_CHUNK):
                            stdout_target.write(
                                bgzf_block(raw[off : off + _BGZF_CHUNK])
                            )
                        stdout_target.write(BGZF_EOF)
                        stdout_target.flush()
                        err_stream, err_data = _deliver_stream(
                            kwargs.get("stderr"),
                            "",
                            text=False,
                            fallback_stream=None,
                        )
                        return _CompletedProcess(
                            cmd_list,
                            0,
                            None,
                            err_stream,
                            stdout_data=None,
                            stderr_data=err_data,
                        )
                    if resolved in htslib_exes:
                        return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return orig_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


@pytest.fixture(scope="module")
def _clinvar_review_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "clinvar-review-xdg")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


@pytest.fixture(autouse=True)
def _share_clinvar_review_cache(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _clinvar_review_cache_dir: Path,
) -> None:
    if (
        request.node.name
        == "test_836_normalized_resource_cache_invalidates_when_source_changes"
    ):
        return
    monkeypatch.setenv("XDG_CACHE_HOME", str(_clinvar_review_cache_dir))


@pytest.fixture(scope="module")
def _shared_clinvar_inputs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "clinvar-review-inputs")
    root = cache_dir / "v1"
    ready = root / "complete"
    if not ready.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"v1.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not ready.is_file():
                shutil.rmtree(root, ignore_errors=True)
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                try:
                    hg19_dir = staging / "hg19_mito"
                    hg19_dir.mkdir()
                    write_fasta(staging / "ref_chr1.fa", {"chr1": SEQ})
                    write_fasta(staging / "ref_1.fa", {"1": SEQ})
                    write_fasta(
                        hg19_dir / "ref_chr1_chrM.fa",
                        {"chr1": SEQ, "chrM": "A" * 16571},
                    )
                    bgzip_index_fast(vcf(staging / "res_mnv.vcf", [MNV], resource=True))
                    bgzip_index_fast(
                        vcf(
                            staging / "res_mnv_snv.vcf",
                            [
                                MNV,
                                "16 VCVsnv C T . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
                            ],
                            resource=True,
                        )
                    )
                    bgzip_index_fast(vcf(staging / "sample_parts.vcf", PARTS))
                    bgzip_index_fast(
                        vcf(staging / "sample_c_a.vcf", ["11 . C A 99 PASS . GT 0/1"])
                    )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
    return {
        "ref_chr1": root / "ref_chr1.fa",
        "ref_1": root / "ref_1.fa",
        "ref_chr1_chrM": root / "hg19_mito" / "ref_chr1_chrM.fa",
        "res_mnv": root / "res_mnv.vcf.gz",
        "res_mnv_snv": root / "res_mnv_snv.vcf.gz",
        "sample_parts": root / "sample_parts.vcf.gz",
        "sample_c_a": root / "sample_c_a.vcf.gz",
    }


@pytest.mark.parametrize(
    "case",
    ["minimal_formats", "missing_end", "uncarried_mnv", "multiallelic", "uppercase"],
)
def test_837_review_phased_mnv_findings_survive_valid_input_representations(
    tmp_path, _shared_clinvar_inputs, case
):
    ref = _shared_clinvar_inputs["ref_chr1"]
    rows = list(PARTS)
    extra = ()
    if case == "missing_end":
        rows.append("14 . T C 99 PASS END=. GT:PS 0|1:11")
        extra = ('##INFO=<ID=END,Number=1,Type=Integer,Description="End">',)
    if case == "uncarried_mnv":
        rows.insert(1, "11 . CC AA 99 PASS . GT:PS 0|0:11")
    if case == "multiallelic":
        rows = ["11 . C A,G 99 PASS . GT:PS 1|2:11", "12 . C A 99 PASS . GT:PS 1|0:11"]
    sample = vcf(tmp_path / "sample.vcf", rows, info_headers=extra)
    if case == "minimal_formats":
        sample.write_text(
            "".join(
                s
                for s in sample.read_text(encoding="utf-8").splitlines(keepends=True)
                if not s.startswith(("##FORMAT=<ID=DP,", "##FORMAT=<ID=GQ,"))
            ),
            encoding="utf-8",
        )
    if case == "uppercase":
        raw_res = vcf(tmp_path / "resource.vcf", [MNV], resource=True)
        resource = type(raw_res)(
            bgzip_index_fast(raw_res, tmp_path / "resource.VCF.gz")
        )
    else:
        resource = _shared_clinvar_inputs["res_mnv"]
    out = tmp_path / "out"
    (finding,) = records(annotate(out, sample, resource, ref))
    assert finding[3:5] == ["CC", "AA"]
    if case == "multiallelic":
        assert finding[9].split(":")[0] == "1|0"
    if case == "missing_end":
        document = json.loads(
            next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
        )
        assert document["metrics"]["clinvar_mnv_indexed_records"] == 2
        assert len(records(out / "clinvar_annotated.vcf.gz")) == 4


def test_837_variant_only_gap_does_not_establish_a_reference_base(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = vcf(tmp_path / "sample.vcf", [PARTS[0], "13 . G A 99 PASS . GT:PS 0|1:11"])
    resource = vcf(
        tmp_path / "resource.vcf",
        ["11 . CCG ACA . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
        resource=True,
    )
    assert records(annotate(tmp_path / "out", sample, resource, ref)) == []


@pytest.mark.parametrize("geneinfo", ["", ";GENEINFO=BRCA2:675"])
def test_837_mnv_without_replacement_gene_evidence_keeps_component_carrier(
    tmp_path, _shared_clinvar_inputs, geneinfo
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = _shared_clinvar_inputs["sample_parts"]
    resource = vcf(
        tmp_path / "resource.vcf",
        [
            "11 component C A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
            f"11 combined CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP{geneinfo} GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    (gene,) = report(out)["sections"]["clinvar"]["genes"]
    assert (gene["gene"], gene["heterozygous"], gene["status"]) == (
        "MUTYH",
        1,
        "carrier",
    )


def test_837_two_mnvs_proven_on_one_haplotype_report_carrier(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [*PARTS, "15 . A G 99 PASS . GT:PS 0|1:11", "16 . C T 99 PASS . GT:PS 0|1:11"],
    )
    resource = vcf(
        tmp_path / "resource.vcf",
        [
            MNV,
            "15 VCVsecond AC GT . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    (gene,) = report(out)["sections"]["clinvar"]["genes"]
    assert (gene["heterozygous"], gene["status"]) == (2, "carrier")


@pytest.mark.parametrize(
    ("genotype", "phase_set", "status", "phase"),
    [
        ("0|1", "11", "carrier", "cis"),
        ("1|0", "11", "biallelic", "trans"),
        ("0|1", "12", "possible_biallelic", "unknown"),
    ],
)
def test_837_composed_mnv_and_phased_snv_share_report_phase_rules(
    tmp_path, _shared_clinvar_inputs, genotype, phase_set, status, phase
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            *PARTS,
            f"16 . C T 99 PASS . GT:PS {genotype}:{phase_set}",
        ],
    )
    resource = _shared_clinvar_inputs["res_mnv_snv"]
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    (gene,) = report(out)["sections"]["clinvar"]["genes"]
    assert (gene["status"], gene["phase"]) == (status, phase)


@pytest.mark.parametrize(
    ("snv_ps", "other_ps", "retained"),
    [("20", "10", True), ("", "10", True), ("10", "20", True), ("10", "10", False)],
)
def test_mnv_only_subtracts_components_in_the_same_phase_set(
    snv_ps, other_ps, retained
):
    snv = {
        "chrom": "1",
        "pos": 11,
        "ref": "C",
        "alt": "A",
        "genotype": "1|0",
        "phase_set": snv_ps,
    }
    parts = [
        {**snv, "pos": pos, "format": "GT:PS", "sample": f"1|0:{ps}"}
        for pos, ps in [(11, "10"), (12, other_ps)]
    ]
    mnv = {
        **snv,
        "ref": "CC",
        "alt": "AA",
        "phase_set": "10",
        clinical_evidence.COMPONENTS: json.dumps(parts),
    }

    result = clinical_evidence.nonredundant_calls([mnv, snv])
    assert (snv in result) is retained


def test_841_table_keeps_review_vectors_separate_for_each_alt(tmp_path):
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 . C A,G 99 PASS CLNSIG=Pathogenic,Conflicting;CLNREVSTAT=no_assertion_criteria_provided,reviewed_by_expert_panel;WGSE_CLINVAR_ID=V1,V2;CLNSIGCONF=.,Likely_pathogenic_(2) GT 1/2"
        ],
        info_headers=tuple(
            f'##INFO=<ID={tag},Number=A,Type=String,Description="{tag}">'
            for tag in ("CLNSIG", "CLNREVSTAT", "WGSE_CLINVAR_ID", "CLNSIGCONF")
        ),
    )
    lines = sample.read_text(encoding="utf-8").splitlines()
    header = variant_table.parse_header(s for s in lines if s.startswith("#"))
    rows = [
        dict(zip(variant_table.COLUMN_NAMES, row, strict=True))
        for row in variant_table.variant_rows(
            (s for s in lines if not s.startswith("#")), header
        )
    ]
    assert [
        (r["clinvar_id"], r["clinvar_review_stars"], r["clinvar_conflict_evidence"])
        for r in rows
    ] == [("V1", 0, None), ("V2", 3, "Likely_pathogenic_(2)")]


def test_841_transferred_review_stars_follow_each_resource_alt(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf", ["11 . C A,G 99 PASS . GT:DP:GQ:AD 1/2:30:99:0,15,15"]
    )
    resource = vcf(
        tmp_path / "resource.vcf",
        [
            "11 VCVsite C A,G . PASS CLNSIG=Pathogenic,Pathogenic;CLNREVSTAT=no_assertion_criteria_provided,reviewed_by_expert_panel;CLNDN=MAP GT 0/1",
        ],
        resource=True,
    )
    for tag in ("CLNSIG", "CLNREVSTAT"):
        resource.write_text(
            resource.read_text(encoding="utf-8").replace(
                f"ID={tag},Number=.", f"ID={tag},Number=A"
            ),
            encoding="utf-8",
        )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    from tests.test_clinvar_matching import table

    calls = table(out / "clinvar_pathogenic.confidence.tsv")
    assert [(c["alt"], c["WGSE_CLINVAR_STARS"]) for c in calls] == [
        ("A", "0"),
        ("G", "3"),
    ]


def test_841_conflict_confidence_never_changes_pathogenic_counts_or_warnings(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 . C A 99 PASS . GT:DP:GQ:AD 0/1:3:99:1,2",
            "14 . T C 99 PASS . GT:DP:GQ:AD 0/1:3:99:1,2",
        ],
    )
    resource = vcf(
        tmp_path / "resource.vcf",
        [
            "11 . C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1",
            "14 . T C . PASS CLNSIG=Conflicting_classifications_of_pathogenicity;CLNSIGCONF=Likely_pathogenic_(2);CLNDN=MAP GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    document = json.loads(
        next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
    )
    assert document["metrics"]["confidence_low"] == 1
    assert document["metrics"]["clinvar_conflict_confidence_low"] == 1
    assert [w["code"] for w in document["warnings"]].count(
        "low_confidence_findings"
    ) == 1
    assert [w["code"] for w in document["warnings"]].count(
        "low_confidence_conflicts"
    ) == 1


@pytest.mark.parametrize("mito_length", [16569, 16570])
def test_836_only_known_hg19_mito_resource_incompatibility_is_excluded(
    tmp_path, _shared_clinvar_inputs, mito_length
):
    ref = _shared_clinvar_inputs["ref_chr1_chrM"]
    sample = _shared_clinvar_inputs["sample_c_a"]
    resource = vcf(
        tmp_path / "resource.vcf",
        ["11 . C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
        resource=True,
    )
    resource.write_text(
        resource.read_text(encoding="utf-8").replace(
            "#CHROM", f"##contig=<ID=MT,length={mito_length}>\n#CHROM"
        )
        + "MT\t1\t.\tA\tG\t.\tPASS\tCLNSIG=Pathogenic;CLNDN=MAP\tGT\t0/1\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    if mito_length == 16570:
        with pytest.raises(WGSExtractError, match="mismatch"):
            annotate(out, sample, resource, ref)
    else:
        assert len(records(annotate(out, sample, resource, ref))) == 1
        document = json.loads(
            next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
        )
        assert [
            w["details"]["count"]
            for w in document["warnings"]
            if w["code"] == "annotation_mito_reference_incompatible"
        ] == [1]


def test_836_indexed_headerless_contigs_still_normalize_and_restore_names(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_chr1"]
    sample = vcf(tmp_path / "sample.vcf", ["6 . AA A 99 PASS . GT 0/1"])
    sample.write_text(
        "".join(
            s
            for s in sample.read_text(encoding="utf-8").splitlines(keepends=True)
            if not s.startswith("##contig")
        ),
        encoding="utf-8",
    )
    sample = type(sample)(bgzip_index_fast(sample))
    resource = vcf(
        tmp_path / "resource.vcf",
        ["5 . AAA AA . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
        resource=True,
    )
    (finding,) = records(annotate(tmp_path / "out", sample, resource, ref))
    assert finding[:2] == ["1", "2"]


def test_836_cadd_snv_indexed_subset_avoids_unrelated_resource_records(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = _shared_clinvar_inputs["sample_c_a"]
    scores = tmp_path / "cadd.tsv"
    # Stale rows at 1 (the FASTA has A) are never examined: only the rows at
    # the sample's SNVs are normalized (issue #1325 drops stale rows it does).
    scores.write_text(
        "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED\n"
        + "1\t1\tT\tG\t0.1\t10\n" * 10000
        + "1\t2\tC\tG\t0.1\t10\n" * 20000
        + "1\t11\tC\tA\t0.9\t40\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    result = cadd(
        AnnotateCaddParams(
            vcf_input=sample, ref=ref, cadd_file=scores, outdir=out, threads=1
        )
    )
    (finding,) = records(out / "cadd_annotated.vcf.gz")
    assert "CADD_PHRED=40" in finding[7]
    assert all(w.code != "annotation_ref_mismatch_excluded" for w in result.warnings)


def test_836_normalized_resource_cache_invalidates_when_source_changes(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = _shared_clinvar_inputs["sample_c_a"]
    resource = vcf(
        tmp_path / "resource.vcf",
        ["11 . C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    annotate(out, sample, resource, ref)
    document = json.loads(
        next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
    )
    assert document["metrics"]["annotation_normalization_cache_hit"] is True
    resource.write_text(
        resource.read_text(encoding="utf-8").replace("Pathogenic", "Benign"),
        encoding="utf-8",
    )
    assert records(annotate(out, sample, resource, ref)) == []


def test_normalized_resource_replaced_with_same_size_and_mtime(
    tmp_path, _shared_clinvar_inputs
):
    ref = _shared_clinvar_inputs["ref_1"]
    sample = _shared_clinvar_inputs["sample_c_a"]
    resource = vcf(
        tmp_path / "resource.vcf",
        ["11 . C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
        resource=True,
    )
    out = tmp_path / "out"
    assert len(records(annotate(out, sample, resource, ref))) == 1
    previous = resource.stat()
    replacement = tmp_path / "replacement.vcf"
    replacement.write_bytes(resource.read_bytes().replace(b"\tC\tA\t", b"\tC\tT\t"))
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(resource)
    assert records(annotate(out, sample, resource, ref)) == []


def test_chain_skips_clinvar_without_fasta_and_keeps_other_annotations(tmp_path):
    sample = vcf(tmp_path / "sample.vcf", ["11 . C A 99 PASS . GT 0/1"])
    sample.write_text(
        sample.read_text(encoding="utf-8").replace(
            "#CHROM", "##reference=GRCh38\n#CHROM"
        ),
        encoding="utf-8",
    )
    library = tmp_path / "lib" / "downloads"
    library.mkdir(parents=True)
    bgzip_index_fast(
        vcf(
            library / "clinvar_hg38.vcf",
            ["11 . C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
            resource=True,
        )
    )
    from tests.vcf_annotation_helpers import _tsv

    _tsv(
        library / "revel_hg38.tsv.gz",
        "#Chr\tStart\tEnd\tRef\tAlt\tScore",
        ["1 11 11 C A 0.9"],
    )
    result = chain(
        AnnotateChainParams(
            vcf_input=sample,
            ref=tmp_path / "lib",
            outdir=tmp_path / "out",
            annotations="clinvar,revel",
        )
    )
    assert any(
        w.code == "annotation_skipped" and "--ref" in w.message for w in result.warnings
    )
    (finding,) = records(tmp_path / "out" / "chain_annotated.vcf.gz")
    assert "REVEL=0.9" in finding[7]
