"""Reference evidence for PGS scoring and ancestry calibration."""

import gzip
import hashlib
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from tests.htslib_helpers import needs_htslib
from tests.online_only_helpers import _forbid_reads
from tests.test_online_only_approvals import _offline
from tests.test_pgs import (
    FIXTURES,
    GOOD_REFERENCE,
    _calibrated,
    _calibrated_world,
    _gvcf_score,
    _params,
    _reference,
)
from tests.test_pgs import _init_pgs_world_cache as _init_pgs_world_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import ancestry_reference, execution_context, pgs_reference
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import fingerprint
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.mark.parametrize("bad_side", ["base", "rebuilt"])
def test_package_rejects_nonfinite_shared_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_side: str
) -> None:
    import numpy as np

    from scripts.pgs_reference import package

    monkeypatch.setattr(package.pgs, "CURATED", {"test": "PGS1"})
    monkeypatch.setattr(
        package, "fit", lambda *_: {"norm1_resid_std": 1, "norm2_converged": True}
    )
    ancestry = tmp_path / "ancestry.npz"
    np.savez(ancestry, pca_scores=np.zeros((2, 5)), pca_region=["A", "A"])
    (tmp_path / "pcs").mkdir()
    (tmp_path / "pcs/samples.tsv").write_text(
        "IID\ttraining_row\na\t0\nb\t1\n", encoding="ascii"
    )
    scores = tmp_path / "scores"
    scores.mkdir()
    for filename, text in {
        "summary.json": '{"PGS1":{"offset":0,"rows":1,"sha256":"same","reasons":{}}}',
        "panel.sscore": "IID\tPGS1_SUM\na\t1\nb\t2\n",
        "panel.afreq": "ID\tALT_FREQS\nrs1\t0.5\n",
        "region_A.afreq": "ID\tALT_FREQS\nrs1\t0.5\n",
        "PGS1.rows.tsv": "row\tid\teffect_is_alt\n0\trs1\t1\n",
    }.items():
        (scores / filename).write_text(text, encoding="ascii")
    np.save(
        scores / "PGS1.overlap_correction.npy",
        [np.nan if bad_side == "rebuilt" else 0, 0],
    )
    base = tmp_path / "base.npz"
    info = {
        "ancestry_reference_sha256": hashlib.sha256(ancestry.read_bytes()).hexdigest(),
        "scores": {"PGS1": {"scoring_file_sha256": "same"}},
        "populations": {},
    }
    np.savez(
        base,
        info=json.dumps(info),
        training_rows=[0, 1],
        PGS1_scores=[np.nan if bad_side == "base" else 1, 999],
        PGS1_rows=[1],
        PGS1_frequency=[32768],
    )
    with pytest.raises(SystemExit, match="PGS1.*non-finite"):
        package.package(tmp_path, ancestry, ["PGS1"], base)


@needs_htslib
@pytest.mark.parametrize("asset", ["calibration", "ancestry"])
def test_2516_pgs_reports_a_late_reference_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asset: Literal["calibration", "ancestry"],
) -> None:
    library = tmp_path / "genome"
    world = _calibrated_world(library, monkeypatch)
    module = pgs_reference if asset == "calibration" else ancestry_reference
    reference = module.path(str(library))
    _offline(monkeypatch, reference)
    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        attempts = _forbid_reads(patch, {reference})
        refused = _calibrated(world, tmp_path / "refused")
        assert refused.exit_code != 0
        assert (
            f"Make {reference.name} available on this device first."
            in refused.error.message
        )
        assert attempts == []

    approved = frozenset({execution_context.online_only_key(reference)})
    with execution_context.bound(server_job=True, approved_online_only=approved):
        result = _calibrated(world, tmp_path / "approved")
        assert result.exit_code == 0, result.error
        assert result.details["percentile_status"] == "calibrated"


@needs_htslib
@pytest.mark.parametrize("indexed", [False, True])
def test_1928_batch_matches_individual_scores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], indexed: bool
) -> None:
    gvcf = tmp_path / "input.vcf"
    text = (FIXTURES / "sample.vcf").read_text(encoding="utf-8")
    if indexed:
        text = text.replace("#CHROM", "##GVCFBlock20-100=minGQ=20\n#CHROM")
    # This deletion starts at an unscored locus but overlaps both scores.
    gvcf.write_text(
        text + "chr1\t88\t.\tCCCCCCCCC\tC\t.\tPASS\t.\tGT\t0/1\n", encoding="utf-8"
    )
    if indexed:
        gvcf = Path(bgzip_index_fast(gvcf))
    cache = tmp_path / "pgs_catalog"
    cache.mkdir()
    ids = ("PGS999998", "PGS999999")
    for pgs_id, rows in zip(
        ids,
        (
            "1\t10\tG\tA\t1\n1\t70\tA\tC\t2\n1\t70\tA\tC\t3\n1\t95\tT\tC\t4\n",
            "1\t95\tT\tC\t2\n1\t70\tA\tC\t3\n1\t20\tC\tT\t4\n1\t30\tA\tG\t5\n",
        ),
        strict=True,
    ):
        url = (
            f"https://ftp.ebi.ac.uk/pub/databases/spot/pgs/scores/{pgs_id}/score.txt.gz"
        )
        (cache / f"{pgs_id}.json").write_text(
            json.dumps(
                {"ftp_harmonized_scoring_files": {"GRCh38": {"positions": url}}}
            ),
            encoding="utf-8",
        )
        (cache / f"{pgs_id}_GRCh38.txt.gz").write_bytes(
            gzip.compress(
                (
                    f"#pgs_id={pgs_id}\n#genome_build=GRCh38\n"
                    "chr_name\tchr_position\teffect_allele\tother_allele\teffect_weight\n"
                    f"{rows}"
                ).encode()
            )
        )

    params = api.HealthPgsParams(
        input=gvcf, build="GRCh38", outdir=tmp_path, ref=_reference(tmp_path)
    )
    singles = [api.health.pgs(replace(params, pgs_id=pgs_id)) for pgs_id in ids]
    files = {
        f.path: Path(f.path).read_bytes()
        for result in singles
        for f in result.outputs
        if f.role in {"pgs", "pgs_table"}
    }

    main(
        [
            "health",
            "pgs",
            "--input",
            str(gvcf),
            "--build",
            "GRCh38",
            "--outdir",
            str(tmp_path),
            "--ref",
            str(params.ref),
            "--json",
            "--pgs-ids",
            *ids,
        ]
    )
    batch = json.loads(capsys.readouterr().out)

    assert batch["metrics"]["scores_total"] == 2
    assert batch["details"]["scores"] == [result.details for result in singles]
    first, second = batch["details"]["scores"]
    assert first["match_counts"] == {
        "called": 1,
        "callable_reference": 2,
        "overlapping_nonreference": 1,
    }
    assert first["score_sum"] == 11
    assert second["score_sum"] == 14
    assert first["reference_evidence"]["site_states"]["callable_reference"] == 1
    assert second["reference_evidence"]["site_states"]["uncovered"] == 1
    assert {
        f["path"]: Path(f["path"]).read_bytes()
        for f in batch["outputs"]
        if f["role"] in {"pgs", "pgs_table"}
    } == files
    if not indexed:
        singleton_batch = api.health.pgs(replace(params, pgs_ids=ids[:1]))
        assert singleton_batch.metrics["scores_total"] == 1
        assert singleton_batch.details == {"scores": [singles[0].details]}


@needs_htslib
def test_1928_off_target_symbolic_record_still_identifies_gvcf(tmp_path: Path) -> None:
    result = _gvcf_score(
        tmp_path,
        ["##fileformat=VCFv4.2", "##contig=<ID=chr1,length=100>"],
        [
            "chr1\t20\t.\tC\tT\t.\tPASS\t.\tGT:GQ:DP\t0/0:0:20",
            "chr1\t60\t.\tC\t<*>\t.\tPASS\tEND=100\tGT:GQ:DP\t0/0:50:20",
        ],
    )
    assert result.metrics["score_sum"] is None
    details = result.details
    assert details is not None
    assert details["match_counts"] == {"low_quality_reference": 1, "not_assessed": 1}


@needs_htslib
def test_1928_string_end_deletion_is_not_missed_in_indexed_input(
    tmp_path: Path,
) -> None:
    gvcf = tmp_path / "input.vcf"
    text = (
        (FIXTURES / "sample.vcf")
        .read_text(encoding="utf-8")
        .replace("ID=END,Number=1,Type=Integer", "ID=END,Number=1,Type=String")
    )
    text = text.replace("#CHROM", "##GVCFBlock20-100=minGQ=20\n#CHROM").replace(
        "chr1\t20\t",
        "chr1\t15\t.\tC\t<DEL>\t.\tPASS\tEND=50\tGT\t0/1\nchr1\t20\t",
    )
    gvcf.write_text(text, encoding="utf-8")

    result = api.health.pgs(
        replace(
            _params(tmp_path),
            input=Path(bgzip_index_fast(gvcf)),
            ref=_reference(tmp_path),
        )
    )

    assert result.details is not None
    assert result.details["match_counts"] == {
        "called": 1,
        "overlapping_nonreference": 3,
        "uncovered": 2,
    }


@needs_htslib
@pytest.mark.parametrize(
    ("records", "reason"),
    [
        pytest.param(
            [
                GOOD_REFERENCE,
                "chr1\t20\t.\tCC\tC,T\t.\tPASS\t.\tGT\t1/2",
            ],
            "overlapping_nonreference",
            id="spanning-deletion-anchor",
        ),
        pytest.param(
            [GOOD_REFERENCE.replace("\t1\t", "\t20\t", 1).replace("0/0:", "0:")],
            "no_call",
            id="haploid-reference-anchor",
        ),
        pytest.param(
            [GOOD_REFERENCE.replace("0/0:", "0:")],
            "no_call",
            id="haploid-reference-interior",
        ),
    ],
)
def test_1898_gvcf_scores_only_diploid_nonvariant_sites(
    tmp_path: Path, records: list[str], reason: str
) -> None:
    result = _gvcf_score(
        tmp_path, ["##fileformat=VCFv4.2", "##contig=<ID=chr1,length=100>"], records
    )
    assert result.metrics["variants_matched"] == 0
    assert result.metrics["score_sum"] is None
    assert result.details is not None
    assert result.details["match_counts"][reason] == 1


@needs_htslib
def test_1898_haploid_reference_does_not_end_a_clair3_deletion_shadow(
    tmp_path: Path,
) -> None:
    result = _gvcf_score(
        tmp_path,
        ["##fileformat=VCFv4.2", "##contig=<ID=chr1,length=100>", "##source=Clair3"],
        [
            "chr1\t18\t.\tC\t<*>\t.\tPASS\t.\tGT:GQ:DP\t./.:0:40",
            "chr1\t19\t.\tC\t<*>\t.\tPASS\t.\tGT:GQ:DP\t0:50:20",
            "chr1\t20\t.\tC\t<*>\t.\tPASS\t.\tGT:GQ:DP\t0/0:50:20",
        ],
    )
    assert result.metrics["variants_matched"] == 0
    assert result.details is not None
    assert result.details["match_counts"]["low_quality_reference"] == 1


@needs_htslib
@pytest.mark.parametrize(
    ("build", "contig"),
    [
        ("GRCh37", "ID=chr1,length=248387328"),
        ("GRCh38", "length=248387328,ID=chr1"),
    ],
)
def test_1898_chm13_vcf_is_not_a_supported_scoring_build(
    tmp_path: Path, build: str, contig: str
) -> None:
    vcf = tmp_path / "input.vcf"
    vcf.write_text(
        (FIXTURES / "variants.vcf")
        .read_text(encoding="utf-8")
        .replace("ID=chr1,length=100", contig),
        encoding="utf-8",
    )
    scoring = tmp_path / "score.txt"
    scoring.write_text(
        (FIXTURES / "additive.txt")
        .read_text(encoding="utf-8")
        .replace("GRCh38", build),
        encoding="utf-8",
    )
    with pytest.raises(api.CommandFailed, match="VCF contig lengths disagree"):
        api.health.pgs(
            replace(_params(tmp_path), input=vcf, scoring_file=scoring, build=build)
        )


@needs_htslib
def test_1898_chm13_fasta_cannot_supply_grch38_reference_alleles(
    tmp_path: Path,
) -> None:
    ref = _reference(tmp_path)
    index = ref.with_suffix(".fa.fai")
    # Keep only the scored bases in the fixture, but declare CHM13's dictionary.
    index.write_text(
        index.read_text(encoding="utf-8").replace("\t100\t", "\t248387328\t", 1),
        encoding="utf-8",
    )
    with pytest.raises(
        api.CommandFailed, match="Reference FASTA contig lengths disagree"
    ):
        api.health.pgs(
            replace(_params(tmp_path), input=FIXTURES / "sample.vcf", ref=ref)
        )


@needs_htslib
def test_1630_lowercase_vcf_alleles_keep_pgs_dosages(tmp_path: Path) -> None:
    vcf = tmp_path / "lowercase.vcf"
    text = (FIXTURES / "variants.vcf").read_text(encoding="utf-8")
    vcf.write_text(
        text.replace("\tA\tG\t", "\ta\tg\t").replace("\tC\tT\t", "\tc\tT\t"),
        encoding="utf-8",
    )

    result = api.health.pgs(replace(_params(tmp_path), input=vcf))

    assert result.metrics["score_sum"] == pytest.approx(1.0)
    assert result.details["match_counts"] == {"called": 2, "missing": 3, "no_call": 1}


@pytest.fixture(scope="module")
def _ancestry_gvcf_cache(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[tuple[bool, str, str], tuple[Path, Path]]]:
    return shared_basetemp_cache(tmp_path_factory, "pgs-ancestry-gvcfs"), {}


@needs_htslib
@pytest.mark.parametrize(
    ("header_lengths", "direct_gvcf", "prefix", "marker"),
    [
        (True, True, "chr", "symbolic"),
        (True, True, "", "wgseReferenceEvidence"),
        (True, True, "", "GVCFBlock"),
        (True, False, "chr", "symbolic"),
        (False, True, "chr", "symbolic"),
        (False, False, "chr", "symbolic"),
        (False, False, "", "wgseReferenceEvidence"),
        (False, False, "", "GVCFBlock"),
    ],
)
def test_863_ancestry_projection_takes_only_callable_reference_from_the_gvcf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _ancestry_gvcf_cache: tuple[Path, dict[tuple[bool, str, str], tuple[Path, Path]]],
    header_lengths: bool,
    direct_gvcf: bool,
    prefix: str,
    marker: str,
) -> None:
    """Issue #863: missing ancestry sites became hom-ref even where the
    caller's gVCF says no read covered them."""
    world = _calibrated_world(
        tmp_path / "genome", monkeypatch, whole_genome=True, readonly=True
    )
    calls = tmp_path / "calls"
    calls.mkdir()
    genotypes = world["world"]["genotypes"]
    half = len(genotypes) // 2
    uncovered = {i for i, g in enumerate(genotypes[:half]) if g == 0}
    uncovered = set(sorted(uncovered)[-4:])
    # #1898: a haploid reference call must not contribute to the diploid
    # ancestry projection used for PGS percentile calibration either.
    haploid = next(
        i for i, g in enumerate(genotypes[:half]) if g == 0 and i not in uncovered
    )
    cache_root, vcf_cache = _ancestry_gvcf_cache
    cache_key = (header_lengths, prefix, marker)
    cached_pair = vcf_cache.get(cache_key)
    if cached_pair is None:
        slot = cache_root / f"{int(header_lengths)}_{prefix or 'nochr'}_{marker}"
        required = ("v.g.vcf.gz", "v.g.vcf.gz.tbi", "v.vcf.gz", "v.vcf.gz.tbi")
        if not (
            (slot / "complete").is_file()
            and all((slot / name).is_file() for name in required)
        ):
            cache_root.mkdir(parents=True, exist_ok=True)
            with build_lock(str(slot) + ".lock"):
                if not (
                    (slot / "complete").is_file()
                    and all((slot / name).is_file() for name in required)
                ):
                    staging = cache_root / f"{slot.name}.{os.getpid()}.staging"
                    if staging.exists():
                        shutil.rmtree(staging)
                    staging.mkdir(parents=True)
                    try:
                        # Reference evidence covers chr1-chr11; chr12-chr22's
                        # absent sites have no reads, not a hom-ref genotype.
                        lines = [
                            "##fileformat=VCFv4.2",
                            *(
                                f"##contig=<ID={prefix}{c}{',length=40000' if header_lengths else ''}>"
                                for c in range(1, 23)
                            ),
                            *(
                                [
                                    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
                                    '##ALT=<ID=*,Description="Any other allele">',
                                ]
                                if marker == "symbolic"
                                else [f"##{marker}=<ID=reference>"]
                            ),
                            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
                            '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
                            '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">',
                            '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">',
                            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS",
                        ]
                        for i, ((c, pos, ref, alt), g) in enumerate(
                            zip(world["world"]["sites"], genotypes, strict=True)
                        ):
                            if g:
                                gt = ("0/1", "1/1")[g - 1]
                                lines.append(f"{prefix}{c}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT:DP:GQ\t{gt}:30:50")  # fmt: skip
                            elif i in uncovered:
                                lines.append(f"{prefix}{c}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t.\tGT:DP:GQ\t0/0:0:0")  # fmt: skip
                            elif i < half:
                                alt, info = (
                                    ("<*>", f"END={pos}")
                                    if marker == "symbolic"
                                    else (".", ".")
                                )
                                gt = "0" if i == haploid else "0/0"
                                lines.append(f"{prefix}{c}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t{info}\tGT:DP:MIN_DP:GQ\t{gt}:30:30:50")  # fmt: skip
                        plain = staging / "v.g.vcf"
                        plain.write_text("\n".join(lines) + "\n", encoding="utf-8")
                        bgzip_index_fast(plain)
                        variants = staging / "v.vcf"
                        variants.write_text(
                            "\n".join(
                                line
                                for line in lines
                                if (
                                    line.startswith("#")
                                    and not line.startswith(
                                        (
                                            "##wgseReferenceEvidence",
                                            "##GVCFBlock",
                                            "##INFO=<ID=END",
                                            "##ALT=",
                                        )
                                    )
                                )
                                or (
                                    not line.startswith("#")
                                    and not line.split("\t")[9].startswith(
                                        ("0/0:", "0:")
                                    )
                                )
                            )
                            + "\n",
                            encoding="utf-8",
                        )
                        bgzip_index_fast(variants)
                        (staging / "complete").touch()
                        if slot.exists():
                            shutil.rmtree(slot)
                        staging.replace(slot)
                    except BaseException:
                        shutil.rmtree(staging, ignore_errors=True)
                        raise
        cached_pair = (slot / "v.g.vcf.gz", slot / "v.vcf.gz")
        vcf_cache[cache_key] = cached_pair
    gvcf_src, vcf_src = cached_pair
    for src in (gvcf_src, Path(f"{gvcf_src}.tbi"), vcf_src, Path(f"{vcf_src}.tbi")):
        shutil.copy2(src, calls / src.name)
    world["vcf"] = calls / "v.g.vcf.gz" if direct_gvcf else calls / "v.vcf.gz"
    (calls / "v.manifest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "outputs": [
                    {
                        "path": str(path),
                        "role": role,
                        "fingerprint": fingerprint(path),
                    }
                    for path, role in (
                        (world["vcf"], "variants"),
                        (calls / "v.g.vcf.gz", "reference_evidence"),
                    )
                ],
            }
        ),
        encoding="utf-8",
    )

    result = _calibrated(world, tmp_path / "out")
    assert result.exit_code == 0, result.error
    calibration = result.details["ancestry_calibration"]
    second = genotypes[half:]
    assert calibration["pca_sites_fraction"] == pytest.approx(
        (half - len(uncovered) - 1 + int((second > 0).sum())) / len(genotypes)
    )
    assert calibration["pca_missing_site_states"] == {
        "callable_reference": int((genotypes[:half] == 0).sum()) - len(uncovered) - 1,
        "no_call": 1,
        "uncovered": int((second == 0).sum()) + len(uncovered),
    }
    assert result.details["percentile_status"] == "ancestry_projection_incomplete"


@needs_htslib
def test_3155_phase1_closes_genotypes_on_accumulator_error(tmp_path, monkeypatch):
    import sqlite3

    import numpy as np

    from scripts.pgs_reference import validate
    from wgsextract_cli.core import pgs

    scores = tmp_path / "scores"
    scores.mkdir()
    (tmp_path / "pcs").mkdir()
    (tmp_path / "pcs/samples.tsv").write_text("IID\nsample\n")
    (scores / "panel.afreq").write_text("ID\tALT_FREQS\nrs1\t0.5\n")
    (scores / "PGS000001.rows.tsv").write_text("id\teffect_is_alt\nrs1\t1\n")
    np.save(scores / "PGS000001.all.npy", [0])
    # Missing calibration rows is a real invalid-reference error after opening the DB.
    np.savez(
        tmp_path / validate.NAME,
        info=json.dumps(
            {"scores": {"PGS000001": {"rows": 1}}, "frequency_regions": []}
        ),
    )
    with gzip.open(scores / "PGS000001_GRCh38.txt.gz", "wt") as stream:
        stream.write(
            "#pgs_id=PGS000001\n#genome_build=GRCh38\nchr_name\tchr_position\teffect_allele\tother_allele\teffect_weight\n1\t1\tA\tC\t1\n"
        )
    import subprocess

    original_run = subprocess.run

    def export(command, **kwargs):
        if command[0] == "plink2":
            with gzip.open(
                command[command.index("--out") + 1] + ".vcf.gz", "wt"
            ) as stream:
                stream.write(
                    "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422>\n##FORMAT=<ID=GT,Number=1,Type=String,Description=Genotype>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n1\t1\t.\tC\tA\t.\tPASS\t.\tGT\t0/1\n"
                )
            return None
        return original_run(command, **kwargs)

    monkeypatch.setattr("subprocess.run", export)
    databases = []
    original_genotypes = pgs.Genotypes

    def observe_genotypes(*args):
        genotypes = original_genotypes(*args)
        databases.append(genotypes.db)
        return genotypes

    monkeypatch.setattr(pgs, "Genotypes", observe_genotypes)
    with pytest.raises(KeyError, match="PGS000001_rows"):
        validate.phase1(tmp_path, scores, ["sample"])
    assert len(databases) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        databases[0].execute("select 1")
