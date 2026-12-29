"""Reference-backed microarray SNP export (#1892)."""

from __future__ import annotations

import csv
import gzip
import subprocess
import zipfile
from collections.abc import Iterator
from contextvars import Context
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from tests.cli_helpers import parse_wgsextract
from tests.htslib_helpers import needs_htslib
from tests.microarray_template_cache import (
    packaged_templates as packaged_templates,
)
from wgsextract_cli import api
from wgsextract_cli.core.microarray import ref_bases, revisions
from wgsextract_cli.core.microarray.raw_parse import parse_raw_file
from wgsextract_cli.core.microarray.raw_vcf_export import (
    check_template_coordinates,
    checked_source_build,
    export_raw_vcf,
)
from wgsextract_cli.core.microarray.ref_bases import fetch_fasta_bases
from wgsextract_cli.core.utils import ToolExecutionError, UsageError, run_command

pytestmark = needs_htslib


@pytest.fixture(scope="module", autouse=True)
def _reuse_template_ids(packaged_templates: Context) -> Iterator[None]:
    """Reuse packaged microarray template IDs from the cross-worker disk cache."""
    cache_map = packaged_templates.get(revisions._TEMPLATE_ID_CACHE)
    assert cache_map is not None
    token = revisions._TEMPLATE_ID_CACHE.set(cache_map)
    try:
        yield
    finally:
        revisions._TEMPLATE_ID_CACHE.reset(token)


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> Path:
    fasta = tmp_path_factory.mktemp("microarray-vcf-reference") / "GRCh37.fa"
    fasta.write_text(">1\n" + "A" * 100 + "\n>X\n" + "A" * 100 + "\n")
    run_command(["samtools", "faidx", str(fasta)])
    return fasta


def _raw(tmp_path: Path, text: str, archive: str = "plain") -> Path:
    path = tmp_path / (
        "sample.txt" + {"plain": "", "gzip": ".gz", "zip": ".zip"}[archive]
    )
    if archive == "zip":
        with zipfile.ZipFile(path, "w") as handle:
            handle.writestr("sample.txt", text)
    elif archive == "gzip":
        path.write_bytes(gzip.compress(text.encode()))
    else:
        path.write_text(text)
    return path


@pytest.mark.parametrize(
    ("vendor", "archive"),
    [
        # Archive handling precedes vendor parsing. Exercise every container
        # with both row layouts, and exercise all five vendor headers.
        ("23andMe", "plain"),
        ("AncestryDNA", "plain"),
        ("AncestryDNA", "gzip"),
        ("AncestryDNA", "zip"),
        ("MyHeritage", "gzip"),
        ("FTDNA", "zip"),
        ("Living DNA", "plain"),
    ],
)
def test_vendor_archives_normalized_snps_and_conservative_masks(
    tmp_path: Path, reference: Path, archive: str, vendor: str
) -> None:
    rows = [
        ("rsHet", 1, "AG"),
        ("rsHomRef", 2, "AA"),
        ("rsHomAlt", 3, "GG"),
        ("rsPal", 4, "AT"),
        ("rsPalHom", 5, "TT"),
        ("rsMissing", 6, "N-"),
        ("rsIndel", 7, "ID"),
        ("rsConflict", 8, "AA"),
        ("rsConflict2", 8, "GG"),
        ("rsSame", 9, "AG"),
        ("rsSame2", 9, "GA"),
    ]
    body = "".join(
        f"{marker}\t1\t{pos}\t{gt[0]}\t{gt[1]}\n"
        if vendor == "AncestryDNA"
        else f"{marker}\t1\t{pos}\t{gt}\n"
        for marker, pos, gt in rows
    )
    source = _raw(
        tmp_path,
        f"# {vendor}\n# Reference build: GRCh37\n# strand: forward\n" + body,
        archive,
    )
    out = tmp_path / "out.vcf.gz"
    audit = tmp_path / "sites.tsv"
    details = export_raw_vcf(source, out, audit, ref=str(reference))
    records = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%POS\t%REF\t%ALT\t[%GT]\t%WGSE_STATUS\n",
            str(out),
        ],
        capture_output=True,
    ).stdout.splitlines()
    assert records == [
        "1\tA\tG\t0/1\tok",
        "2\tA\t.\t0/0\tok",
        "3\tA\tG\t1/1\tok",
        "4\tA\t.\t./.\tpalindrome_unresolved",
        "5\tA\t.\t./.\tpalindrome_unresolved",
        "6\tA\t.\t./.\tno_call",
        "7\tA\t.\t./.\tindel_code",
        "8\tA\t.\t./.\tduplicate_conflict",
        "9\tA\tG\t0/1\tok",
    ]
    assert details["vcf_sites"] == 9
    assert Path(f"{out}.csi").is_file()
    run_command(
        [
            "bcftools",
            "norm",
            "-c",
            "e",
            "-f",
            str(reference),
            "-o",
            str(tmp_path / "validated.vcf"),
            str(out),
        ]
    )
    queried = run_command(
        ["bcftools", "view", "-H", "-r", "1:1-3", str(out)], capture_output=True
    ).stdout.splitlines()
    assert len(queried) == 3
    header = run_command(
        ["bcftools", "view", "-h", str(out)], capture_output=True
    ).stdout
    assert "##wgseSource=microarray" in header
    assert "##wgseAbsentSites=unknown_not_reference" in header
    with audit.open() as handle:
        assert len(list(csv.DictReader(handle, delimiter="\t"))) == 9


def test_build_must_be_declared_and_not_conflict(
    tmp_path: Path, reference: Path
) -> None:
    raw = _raw(tmp_path, "rs1\t1\t1\tAG\n")
    with pytest.raises(UsageError, match="Cannot verify"):
        export_raw_vcf(
            raw, tmp_path / "a.vcf.gz", tmp_path / "audit.tsv", ref=str(reference)
        )
    parsed = parse_raw_file(raw)
    declared = replace(parsed, export=replace(parsed.export, declared_build="GRCh38"))
    with pytest.raises(UsageError, match="conflicts"):
        checked_source_build(declared, "37", ())


def test_unknown_reference_and_unresolved_strand_audited(
    tmp_path: Path, reference: Path
) -> None:
    raw = _raw(
        tmp_path,
        "# Reference build: GRCh37\n# strand: reverse\nrs1\t1\t1\tGG\nrs2\t1\t101\tAA\nrs3\tX\t2\tA\n",
    )
    out = tmp_path / "a.vcf.gz"
    audit = tmp_path / "audit.tsv"
    details = export_raw_vcf(raw, out, audit, ref=str(reference))
    assert details["counts"] == {"strand_unresolved": 2, "unknown_ref": 1}
    assert "unknown_ref" in audit.read_text()
    records = run_command(
        ["bcftools", "query", "-f", "%CHROM\t%POS\t[%GT]\n", str(out)],
        capture_output=True,
    ).stdout.splitlines()
    assert records == ["1\t1\t./.", "X\t2\t."]


def test_api_publishes_output_set_beside_input(tmp_path: Path, reference: Path) -> None:
    raw = _raw(
        tmp_path, "# Reference build: GRCh37\n# strand: forward\nrs1\t1\t1\tAG\n"
    )
    result = api.microarray.to_vcf(api.MicroarrayToVcfParams(input=raw, ref=reference))
    assert result.status == "ok"
    assert (tmp_path / "WGSEv6/sample_microarray.vcf.gz.csi").is_file()
    assert (tmp_path / "WGSEv6/sample_microarray_sites.tsv").is_file()


def test_source_rule_then_chain_inversion_and_destination_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.microarray_chain_helpers import chain_text, write_chain
    from wgsextract_cli.core.microarray import raw_vcf_export

    raw = _raw(
        tmp_path,
        "# Reference build: GRCh37\n# strand: forward\nrs1\t1\t1501\tAA\nrs2\t1\t3501\tAG\nrs3\t1\t7051\tAA\nrs4\t1\t8051\tGG\nrs5\t1\t9051\tAG\nrs6\t1\t10051\tAA\n",
    )
    parsed = parse_raw_file(raw)
    parsed = replace(
        parsed,
        detection=replace(parsed.detection, ambiguous=False),
        strand_quirks={("rs2", "1", 3501): (frozenset("AG"), frozenset("CT"))},
    )
    monkeypatch.setattr(
        raw_vcf_export, "parse_raw_file", lambda *_args, **_kwargs: parsed
    )
    monkeypatch.setattr(
        raw_vcf_export, "resolve_reference_library", lambda *_args: str(tmp_path)
    )
    write_chain(
        tmp_path,
        "GRCh37_to_GRCh38.chain.gz",
        chain_text(
            ("chr1", 1000, "chr1", "+", 11000, 1000),
            ("chr1", 3000, "chr1", "-", 100000, 1000),
            ("chr1", 7000, "chr1", "+", 20000, 100),
            ("chr1", 8000, "chr1", "+", 20000, 100),
            ("chr1", 9000, "chr1", "+", 30000, 100),
            ("chr1", 9000, "chr1", "+", 40000, 100),
            ("chr1", 10000, "chr1", "+", 30000, 100),
        ),
    )
    fasta = tmp_path / "GRCh38.fa"
    fasta.write_text(">1\n" + "G" * 1_000_000 + "\n")
    run_command(["samtools", "faidx", str(fasta)])
    output, audit = tmp_path / "out.vcf.gz", tmp_path / "audit.tsv"
    details = export_raw_vcf(raw, output, audit, target="38", ref=str(fasta))
    records = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%POS\t%REF\t%ALT\t[%GT]\t%WGSE_STRAND\t%WGSE_INVERTED\n",
            str(output),
        ],
        capture_output=True,
    ).stdout.splitlines()
    assert records == ["11501\tG\tA\t1/1\tforward\t0", "899500\tG\tA\t0/1\tflipped\t1"]
    assert details["counts"] == {
        "liftover_collision": 3,
        "liftover_ambiguous": 1,
        "ok": 2,
    }
    run_command(
        [
            "bcftools",
            "norm",
            "-c",
            "e",
            "-f",
            str(fasta),
            "-o",
            str(tmp_path / "validated.vcf"),
            str(output),
        ]
    )


def test_exact_fingerprint_wins_header_and_rejects_explicit_conflict(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from wgsextract_cli.core.microarray.revisions import Candidate, load_catalogue

    raw = _raw(tmp_path, "# Reference build: GRCh38\nrs1\t1\t1\tAG\n")
    parsed = parse_raw_file(raw)
    revision = replace(load_catalogue()[0], build="GRCh37", template=None)
    detection = replace(
        parsed.detection,
        candidates=(Candidate(revision, 1.0, True, "exact"),),
        ambiguous=False,
    )
    parsed = replace(parsed, detection=detection)
    selected, evidence = checked_source_build(parsed, None, ())
    assert selected == "hg19"
    assert evidence == "exact coordinate fingerprint"
    assert "Exact chip coordinates disagree with the header" in caplog.text
    with pytest.raises(UsageError, match="conflicts"):
        checked_source_build(parsed, "38", ())


@pytest.mark.parametrize(
    "second", ["build 38", "Genome build: 38", "hg38", "T2T-CHM13v2.0"]
)
def test_conflicting_header_builds_need_a_coordinate_fingerprint(
    tmp_path: Path, second: str
) -> None:
    from wgsextract_cli.core.microarray.revisions import Candidate, load_catalogue

    header = f"# reference human assembly build 37\n# {second}\n"
    parsed = parse_raw_file(_raw(tmp_path, f"{header}rs1\t1\t1\tAG\n"))
    for given in (None, "37"):
        with pytest.raises(UsageError, match="more than one genome build"):
            checked_source_build(parsed, given, ())
    revision = replace(load_catalogue()[0], build="GRCh37", template=None)
    exact = replace(
        parsed.detection,
        candidates=(Candidate(revision, 1.0, True, "exact"),),
        ambiguous=False,
    )
    assert checked_source_build(replace(parsed, detection=exact), None, ()) == (
        "hg19",
        "exact coordinate fingerprint",
    )


def test_one_build_named_several_ways_is_not_a_conflict(tmp_path: Path) -> None:
    header = (
        "# reference human assembly build 37 (GRCh37, hg19)\n"
        "# https://example.org/map_search.cgi?taxid=9606&build=36\n"
    )
    parsed = parse_raw_file(_raw(tmp_path, f"{header}rs1\t1\t1\tAG\n"))
    assert checked_source_build(parsed, None, ()) == ("hg19", "file header")


def test_small_template_overlap_does_not_claim_build_verification(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.microarray.revisions import Candidate, load_catalogue

    raw = _raw(tmp_path, "# Reference build: GRCh37\nrs1\t1\t1\tAG\nrs2\t1\t3\tAA\n")
    parsed = parse_raw_file(raw)
    revision = replace(load_catalogue()[0], build="GRCh37", template="23andMe_V3")
    detection = replace(
        parsed.detection,
        candidates=(Candidate(revision, 0.9, False, "markers"),),
        ambiguous=False,
    )
    parsed = replace(parsed, detection=detection)
    body = tmp_path / "raw_file_templates/body/23andMe_V3.txt"
    body.parent.mkdir(parents=True)
    body.write_text("rs1\t1\t1\nrs2\t1\t2\n", encoding="utf-8")
    check = check_template_coordinates(parsed, "hg19", (str(tmp_path),))
    assert (check.shared, check.concordant) == (2, 1)
    assert check.discordant == {("rs2", "1", 3): "1:2"}
    assert check.evidence("file header") == "file header"


def test_single_allele_par_call_is_masked_not_doubled(tmp_path: Path) -> None:
    fasta = tmp_path / "GRCh37.fa"
    fasta.write_text(">X\n" + "A" * 100010 + "\n", encoding="utf-8")
    run_command(["samtools", "faidx", str(fasta)])
    raw = _raw(
        tmp_path,
        "# Reference build: GRCh37\n# strand: forward\nrsPAR\tX\t100001\tA\nrsXY\tXY\t100002\tG\n",
    )
    out, audit = tmp_path / "par.vcf.gz", tmp_path / "par.tsv"
    details = export_raw_vcf(raw, out, audit, ref=str(fasta))
    assert details["counts"] == {"par_haploid": 2}
    records = run_command(
        ["bcftools", "query", "-f", "%POS\t[%GT]\t%WGSE_STATUS\n", str(out)],
        capture_output=True,
    ).stdout.splitlines()
    assert records == ["100001\t.\tpar_haploid", "100002\t.\tpar_haploid"]


@pytest.mark.parametrize("strand", ["forward", "reverse"])
def test_quirk_requires_forward_file_and_matching_pair(
    tmp_path: Path, reference: Path, monkeypatch: pytest.MonkeyPatch, strand: str
) -> None:
    from wgsextract_cli.core.microarray import raw_vcf_export

    raw = _raw(
        tmp_path,
        f"# Reference build: GRCh37\n# strand: {strand}\nrsMatch\t1\t1\tAG\nrsPal\t1\t2\tAT\nrsBad\t1\t3\tAC\n",
    )
    parsed = parse_raw_file(raw)
    rule = (frozenset("AG"), frozenset("CT"))
    parsed = replace(
        parsed,
        detection=replace(parsed.detection, ambiguous=False),
        strand_quirks={
            (marker, "1", pos): rule
            for pos, marker in enumerate(("rsMatch", "rsPal", "rsBad"), 1)
        },
    )
    monkeypatch.setattr(
        raw_vcf_export, "parse_raw_file", lambda *_args, **_kwargs: parsed
    )
    out, audit = tmp_path / "quirk.vcf.gz", tmp_path / "audit.tsv"
    export_raw_vcf(raw, out, audit, ref=str(reference))
    records = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%POS\t[%GT]\t%WGSE_STRAND\t%WGSE_PAL\t%WGSE_STATUS\n",
            str(out),
        ],
        capture_output=True,
    ).stdout.splitlines()
    if strand == "forward":
        assert records == [
            "1\t1/2\tflipped\tno\tok",
            "2\t./.\tforward\tunknown\tstrand_unresolved",
            "3\t./.\tforward\tunknown\tstrand_unresolved",
        ]
    else:
        assert records == [
            f"{pos}\t./.\tunresolved\tunknown\tstrand_unresolved" for pos in (1, 2, 3)
        ]
    with audit.open(encoding="utf-8") as handle:
        pairs = [row["probe_pair"] for row in csv.DictReader(handle, delimiter="\t")]
    assert pairs == (
        ["CT", "unknown", "unknown"] if strand == "forward" else ["unknown"] * 3
    )


@pytest.mark.parametrize(("score", "ambiguous"), [(0.01, False), (0.9, True)])
def test_uncertain_template_does_not_disprove_declared_build(
    tmp_path: Path, score: float, ambiguous: bool
) -> None:
    from wgsextract_cli.core.microarray.revisions import Candidate, load_catalogue

    raw = _raw(tmp_path, "# Reference build: GRCh37\nrs1\t1\t3\tAG\n")
    parsed = parse_raw_file(raw)
    revision = replace(load_catalogue()[0], build="GRCh37", template="23andMe_V3")
    detection = replace(
        parsed.detection,
        candidates=(Candidate(revision, score, False, "closest"),),
        ambiguous=ambiguous,
    )
    body = tmp_path / "raw_file_templates/body/23andMe_V3.txt"
    body.parent.mkdir(parents=True)
    body.write_text("rs1\t1\t1\n", encoding="utf-8")
    parsed = replace(parsed, detection=detection)
    assert checked_source_build(parsed, None, (str(tmp_path),)) == (
        "hg19",
        "file header",
    )
    assert check_template_coordinates(parsed, "hg19", (str(tmp_path),)).shared == 0


def test_prefixed_fasta_contigs_duplicate_ids_and_haploid_calls(tmp_path: Path) -> None:
    fasta = tmp_path / "GRCh37.fa"
    fasta.write_text(
        "".join(
            f">{chrom}\n" + "A" * length + "\n"
            for chrom, length in (
                ("chr1", 10),
                ("chrX", 10),
                ("chrY", 10),
                ("chrM", 16569),
            )
        ),
        encoding="utf-8",
        newline="\n",
    )
    run_command(["samtools", "faidx", str(fasta)])
    raw = _raw(
        tmp_path,
        "# Reference build: GRCh37\n# strand: forward\nrsRepeat\t1\t1\tAA\nrsRepeat\t1\t2\tAG\nrsX\tX\t1\tA\nrsY\tY\t1\tG\nrsMT\tMT\t1\tA\n",
    )
    out, audit = tmp_path / "prefix.vcf.gz", tmp_path / "audit.tsv"
    export_raw_vcf(raw, out, audit, ref=str(fasta))
    records = run_command(
        ["bcftools", "query", "-f", "%CHROM\t%ID\t[%GT]\n", str(out)],
        capture_output=True,
    ).stdout.splitlines()
    assert records == [
        "chr1\t.\t0/0",
        "chr1\t.\t0/1",
        "chrX\trsX\t0",
        "chrY\trsY\t1",
        "chrM\trsMT\t0",
    ]
    header = run_command(
        ["bcftools", "view", "-h", str(out)], capture_output=True
    ).stdout
    assert "##contig=<ID=chrM,length=16569>" in header
    run_command(
        [
            "bcftools",
            "norm",
            "-c",
            "e",
            "-f",
            str(fasta),
            "-o",
            str(tmp_path / "validated.vcf"),
            str(out),
        ]
    )
    assert "rsRepeat" in audit.read_text(encoding="utf-8")


@pytest.mark.parametrize("reference_kind", ["file", "directory"])
def test_packaged_reference_without_samtools_even_with_local_fasta(
    tmp_path: Path,
    reference: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reference_kind: str,
) -> None:
    from wgsextract_cli.core.microarray import raw_vcf_export

    monkeypatch.setattr(raw_vcf_export, "get_tool_path", lambda _tool: None)
    raw = _raw(
        tmp_path,
        "# Reference build: GRCh37\n# strand: forward\nrs3094315\t1\t752566\tAA\n",
    )
    out, audit = tmp_path / "packaged.vcf.gz", tmp_path / "audit.tsv"
    ref = reference if reference_kind == "file" else reference.parent
    details = export_raw_vcf(raw, out, audit, ref=str(ref))
    assert details["counts"] == {"ok": 1}
    assert str(details["reference"]).endswith("grch37.bin.gz")
    assert (
        f"replacing reference FASTA {reference.name} with the packaged reference-base table."
        in caplog.text
    )
    records = run_command(
        ["bcftools", "query", "-f", "%REF\t[%GT]\n", str(out)], capture_output=True
    ).stdout.splitlines()
    assert records == ["G\t1/1"]


def test_rerun_retires_stale_indexes(tmp_path: Path, reference: Path) -> None:
    raw = _raw(
        tmp_path, "# Reference build: GRCh37\n# strand: forward\nrs1\t1\t1\tAG\n"
    )
    params = api.MicroarrayToVcfParams(input=raw, ref=reference)
    api.microarray.to_vcf(params)
    out = tmp_path / "WGSEv6/sample_microarray.vcf.gz"
    stale = [Path(f"{out}.tbi"), out.with_suffix(".tbi"), out.with_suffix(".csi")]
    for path in stale:
        path.write_text("stale", encoding="utf-8")
    api.microarray.to_vcf(params)
    assert all(not path.exists() for path in stale)
    assert Path(f"{out}.csi").is_file()
    run_command(
        ["bcftools", "view", "-r", "1:1-1", "-o", str(tmp_path / "query.vcf"), str(out)]
    )


def test_wrong_build_reference_is_rejected(tmp_path: Path) -> None:
    fasta = tmp_path / "GRCh38.fa"
    fasta.write_text(">1\nAAAA\n", encoding="utf-8")
    run_command(["samtools", "faidx", str(fasta)])
    raw = _raw(
        tmp_path, "# Reference build: GRCh37\n# strand: forward\nrs1\t1\t1\tAA\n"
    )
    with pytest.raises(UsageError, match="verified matching build"):
        export_raw_vcf(
            raw, tmp_path / "wrong.vcf.gz", tmp_path / "audit.tsv", ref=str(fasta)
        )


def test_missing_local_chains_require_data_without_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.errors import DownloadRequired
    from wgsextract_cli.core.microarray import raw_vcf_export

    monkeypatch.setattr(
        raw_vcf_export, "resolve_reference_library", lambda *_args: str(tmp_path)
    )
    raw = _raw(
        tmp_path, "# Reference build: GRCh37\n# strand: forward\nrs1\t1\t1\tAA\n"
    )
    with pytest.raises(DownloadRequired):
        export_raw_vcf(
            raw,
            tmp_path / "missing.vcf.gz",
            tmp_path / "audit.tsv",
            target="38",
            ref=str(tmp_path),
        )


def test_to_vcf_flags_match_liftover_names(tmp_path: Path) -> None:
    args, _ = parse_wgsextract(
        "microarray",
        "to-vcf",
        "--input",
        str(tmp_path / "sample.txt"),
        "--source-build",
        "37",
        "--target",
        "38",
    )
    assert args.source_build == "37"
    assert args.target == "38"


def _template_sample(
    tmp_path: Path,
    rows: list[tuple[str, str, int, str]],
    template: list[tuple[str, str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, tuple[str, ...]]:
    from wgsextract_cli.core.microarray import raw_vcf_export
    from wgsextract_cli.core.microarray.revisions import Candidate, load_catalogue

    raw = _raw(
        tmp_path,
        "# Reference build: GRCh37\n# strand: forward\n"
        + "".join(
            f"{marker}\t{chrom}\t{pos}\t{gt}\n" for marker, chrom, pos, gt in rows
        ),
    )
    parsed = parse_raw_file(raw)
    revision = replace(load_catalogue()[0], build="GRCh37", template="23andMe_V3")
    parsed = replace(
        parsed,
        detection=replace(
            parsed.detection,
            candidates=(Candidate(revision, 0.9, False, "markers"),),
            ambiguous=False,
        ),
    )
    monkeypatch.setattr(
        raw_vcf_export, "parse_raw_file", lambda *_args, **_kwargs: parsed
    )
    body = tmp_path / "raw_file_templates/body/23andMe_V3.txt"
    body.parent.mkdir(parents=True)
    body.write_text(
        "".join(f"{marker}\t{chrom}\t{pos}\n" for marker, chrom, pos in template),
        encoding="utf-8",
    )
    fasta = tmp_path / "GRCh37.fa"
    fasta.write_text(
        ">1\n" + "A" * 5000 + "\n>2\n" + "A" * 5000 + "\n", encoding="utf-8"
    )
    run_command(["samtools", "faidx", str(fasta)])
    return raw, fasta, (str(tmp_path),)


@pytest.mark.parametrize("shared", [999, 1000])
def test_isolated_template_discordance_is_masked_audited_and_warned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    shared: int,
) -> None:
    template = [(f"rs{pos}", "1", pos) for pos in range(1, shared + 1)]
    rows = [
        (marker, chrom, 1001 if pos == 1 else pos, "AG")
        for marker, chrom, pos in template
    ]
    raw, fasta, roots = _template_sample(tmp_path, rows, template, monkeypatch)
    out, audit = tmp_path / "masked.vcf.gz", tmp_path / "audit.tsv"
    details = export_raw_vcf(raw, out, audit, ref=str(fasta), template_roots=roots)
    assert details["counts"] == {"ok": shared - 1, "template_coordinate_conflict": 1}
    assert details["build_evidence"] == (
        "file header"
        if shared < 1000
        else "file header; template coordinates concordant for 999 of 1000 shared markers (1 masked)"
    )
    assert "Masked 1 sites" in caplog.text
    with audit.open(encoding="utf-8") as handle:
        conflict = next(
            row
            for row in csv.DictReader(handle, delimiter="\t")
            if row["marker"] == "rs1"
        )
    assert (
        conflict["source_pos"],
        conflict["target_pos"],
        conflict["template_pos"],
        conflict["status"],
    ) == ("1001", "1001", "1:1", "template_coordinate_conflict")
    query = run_command(
        ["bcftools", "query", "-r", "1:1001", "-f", "[%GT]\t%WGSE_STATUS\n", str(out)],
        capture_output=True,
    ).stdout.strip()
    assert query == "./.\ttemplate_coordinate_conflict"
    header = run_command(
        ["bcftools", "view", "-h", str(out)], capture_output=True
    ).stdout
    assert "'template_coordinate_conflict': 1" in header


def test_two_percent_template_discordance_refuses_with_counts_and_examples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = [(f"rs{pos}", "1", pos) for pos in range(1, 1001)]
    rows = [
        (marker, chrom, pos + 1000 if pos <= 20 else pos, "AG")
        for marker, chrom, pos in template
    ]
    raw, fasta, roots = _template_sample(tmp_path, rows, template, monkeypatch)
    with pytest.raises(
        UsageError,
        match=r"20 of 1000 template markers \(2.00%\).*wrong or mixed build.*examples: rs1",
    ):
        export_raw_vcf(
            raw,
            tmp_path / "wrong.vcf.gz",
            tmp_path / "audit.tsv",
            ref=str(fasta),
            template_roots=roots,
        )


@pytest.mark.parametrize("other_chrom_shared", [0, 1000])
def test_local_chromosome_conflict_masks_untemplated_sites_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_chrom_shared: int
) -> None:
    template = [
        (f"rs1_{pos}", "1", pos) for pos in range(1, other_chrom_shared + 1)
    ] + [(f"rs2_{pos}", "2", pos) for pos in range(1, 51)]
    rows = [
        (marker, chrom, pos + 100 if chrom == "2" and pos <= 10 else pos, "AG")
        for marker, chrom, pos in template
    ] + [("not_templated", "2", 200, "AG")]
    raw, fasta, roots = _template_sample(tmp_path, rows, template, monkeypatch)
    out, audit = tmp_path / "chrom.vcf.gz", tmp_path / "audit.tsv"
    details = export_raw_vcf(raw, out, audit, ref=str(fasta), template_roots=roots)
    counts = details["counts"]
    assert counts == (
        {"ok": 1000, "template_chrom_conflict": 51}
        if other_chrom_shared
        else {"template_chrom_conflict": 51}
    )
    genotypes = run_command(
        ["bcftools", "query", "-r", "2", "-f", "[%GT]\n", str(out)], capture_output=True
    ).stdout.splitlines()
    assert genotypes == ["./."] * 51
    if not other_chrom_shared:
        assert details["build_evidence"] == "file header"


def test_indels_no_calls_and_nonprimary_rows_do_not_test_template_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = [(f"rs{pos}", "1", pos) for pos in range(1, 1001)] + [
        ("indel", "1", 4000),
        ("missing", "1", 4001),
        ("partial", "1", 4002),
        ("altcontig", "1", 4003),
    ]
    rows = [(marker, chrom, pos, "AG") for marker, chrom, pos in template[:1000]] + [
        ("indel", "1", 2000, "II"),
        ("missing", "1", 2001, "--"),
        ("partial", "1", 2002, "A-"),
        ("altcontig", "GL1", 2003, "AG"),
    ]
    raw, fasta, roots = _template_sample(tmp_path, rows, template, monkeypatch)
    details = export_raw_vcf(
        raw,
        tmp_path / "excluded.vcf.gz",
        tmp_path / "audit.tsv",
        ref=str(fasta),
        template_roots=roots,
    )
    assert (
        details["build_evidence"]
        == "file header; template coordinates concordant for 1000 of 1000 shared markers (0 masked)"
    )
    assert details["counts"] == {
        "ok": 1000,
        "indel_code": 1,
        "no_call": 2,
        "invalid_coordinate": 1,
    }
    with (tmp_path / "audit.tsv").open(encoding="utf-8") as handle:
        altcontig = next(
            row
            for row in csv.DictReader(handle, delimiter="\t")
            if row["marker"] == "altcontig"
        )
    assert altcontig["status"] == "invalid_coordinate"  # #2853: not unknown_ref.


@pytest.mark.parametrize("conflict", ["coordinate", "chrom"])
@pytest.mark.parametrize("placement", ["unmapped", "collision"])
def test_template_mask_reason_survives_liftover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    conflict: str,
    placement: str,
) -> None:
    """Keep the template reason in counts, headers and audits (#2853)."""
    from tests.microarray_chain_helpers import chain_text, write_chain
    from wgsextract_cli.core.microarray import raw_vcf_export

    template = [("good", "1", 2), ("survivor", "1", 3)] + (
        [("bad", "1", 1)]
        if conflict == "coordinate"
        else [(f"bad{pos}", "2", pos) for pos in range(1, 51)]
    )
    rows = [
        (
            marker,
            chrom,
            pos + 100 if marker.startswith("bad") and pos <= 10 else pos,
            "AG",
        )
        for marker, chrom, pos in template
    ]
    raw, _, roots = _template_sample(tmp_path, rows, template, monkeypatch)
    blocks = [("chr1", 1, "chr1", "+", 1001, 2)]
    if conflict == "chrom":
        blocks.append(("chr2", 10, "chr2", "+", 1010, 40))
    if placement == "collision":
        blocks.append(
            ("chr1", 100, "chr1", "+", 1001, 1)
            if conflict == "coordinate"
            else ("chr2", 100, "chr2", "+", 1010, 10)
        )
    write_chain(tmp_path, "GRCh37_to_GRCh38.chain.gz", chain_text(*blocks))
    monkeypatch.setattr(
        raw_vcf_export, "resolve_reference_library", lambda *_args: str(tmp_path)
    )
    fasta = tmp_path / "GRCh38.fa"
    fasta.write_text(
        ">1\n" + "A" * 5000 + "\n>2\n" + "A" * 5000 + "\n", encoding="utf-8"
    )
    run_command(["samtools", "faidx", str(fasta)])
    out, audit = tmp_path / "lifted.vcf.gz", tmp_path / "audit.tsv"
    details = export_raw_vcf(
        raw, out, audit, target="38", ref=str(fasta), template_roots=roots
    )
    reason = f"template_{conflict}_conflict"
    masked = 1 if conflict == "coordinate" else 50
    # A collision also masks the otherwise valid site in the coordinate case.
    other = (
        {"ok": 1, "liftover_collision": 1}
        if conflict == "coordinate" and placement == "collision"
        else {"ok": 2}
    )
    assert details["counts"] == {reason: masked, **other}
    with audit.open(encoding="utf-8") as handle:
        bad_rows = [
            row
            for row in csv.DictReader(handle, delimiter="\t")
            if row["marker"].startswith("bad")
        ]
    assert len(bad_rows) == masked
    assert {row["status"] for row in bad_rows} == {reason}
    assert bad_rows[0]["target_pos"] == "."
    assert bad_rows[0]["template_pos"] == ("1:1" if conflict == "coordinate" else "2:1")
    header = run_command(
        ["bcftools", "view", "-h", str(out)], capture_output=True
    ).stdout
    assert f"'{reason}': {masked}" in header
    records = run_command(
        ["bcftools", "query", "-f", "[%GT]\t%WGSE_STATUS\n", str(out)],
        capture_output=True,
    ).stdout.splitlines()
    assert all(record in {"0/1\tok", f"./.\t{reason}"} for record in records)


def test_missing_samtools_without_packaged_build_names_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.microarray import raw_vcf_export

    monkeypatch.setattr(raw_vcf_export, "get_tool_path", lambda _tool: None)
    raw = _raw(tmp_path, "# strand: forward\nrs1\t1\t1\tAG\n")
    fasta = tmp_path / "NCBI36.fa"
    fasta.write_text(">1\nAAAA\n", encoding="utf-8")
    run_command(["samtools", "faidx", str(fasta)])
    with pytest.raises(UsageError, match="samtools is required.*no packaged"):
        export_raw_vcf(
            raw,
            tmp_path / "out.vcf.gz",
            tmp_path / "audit.tsv",
            source_build="36",
            ref=str(fasta),
        )


def _write_wrapped_fasta(path: Path, contigs: dict[str, str]) -> None:
    path.write_text(
        "".join(
            f">{name}\n"
            + "".join(f"{seq[i : i + 60]}\n" for i in range(0, len(seq), 60))
            for name, seq in contigs.items()
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("compression", ["plain", "bgzf"])
def test_fetch_fasta_bases_matches_direct_sequence_reads(
    tmp_path: Path, compression: str
) -> None:
    """Sorted, merged faidx lookups (#2863) return exactly the uppercase A/C/G/T
    bases a direct read of each requested position gives."""
    cycle = "ACGTacgtNNRacgTTGCA"
    contigs = {
        "chr1": (cycle * 400)[:7000],
        "chr2": ("ggccAATT" * 300)[:2300],
        "chrX": ("TTTTnnnnACGT" * 100)[:1150],
        "chrM": ("CAGT" * 4143)[:16569],
        "chrUn_extra": "ACGT" * 10,
    }
    fasta = tmp_path / "GRCh37.fa"
    _write_wrapped_fasta(fasta, contigs)
    if compression == "bgzf":
        run_command(["bgzip", "-f", str(fasta)])
        fasta = fasta.with_name("GRCh37.fa.gz")
    run_command(["samtools", "faidx", str(fasta)])
    requested = {
        # Unsorted with duplicates, sites both closer and farther than the
        # merge gap, plus out-of-range positions that must be ignored.
        "1": [6999, 5, 1, 7000, 64, 3000, 5, 0, 7001, 65, 129, 2, 3, 4, 9, 11, 12],
        "X": [1150, 1, 5, 6, 9, 700, 5],
        "2": [2300, 2, 1, 900, 901, 902, 2400],
        "MT": [1, 16569, 8000],
        "Y": [10, 20],
        "22": [1],
    }
    bases = fetch_fasta_bases(fasta, requested)
    by_norm = {"1": "chr1", "2": "chr2", "X": "chrX", "MT": "chrM"}
    expected = {
        (norm, pos): contigs[by_norm[norm]][pos - 1].upper()
        for norm, positions in requested.items()
        if norm in by_norm
        for pos in positions
        if 1 <= pos <= len(contigs[by_norm[norm]])
        and contigs[by_norm[norm]][pos - 1].upper() in "ACGT"
    }
    assert bases == expected
    assert ("1", 9) not in bases  # N stays unknown
    assert ("1", 11) not in bases  # so does an IUPAC ambiguity code
    assert ("1", 5) in bases  # lowercase soft-masked base is uppercased
    assert ("X", 5) not in bases  # lowercase n stays unknown
    assert not any(norm == "Y" for norm, _ in bases)


def test_fetch_fasta_bases_skips_non_rcrs_mitochondrion(tmp_path: Path) -> None:
    fasta = tmp_path / "hg19.fa"
    _write_wrapped_fasta(fasta, {"chr1": "ACGT" * 50, "chrM": "A" * 16571})
    run_command(["samtools", "faidx", str(fasta)])
    bases = fetch_fasta_bases(fasta, {"MT": [1, 2], "1": [200, 1]})
    assert bases == {("1", 1): "A", ("1", 200): "T"}


def _faidx_spy(
    monkeypatch: pytest.MonkeyPatch, fail_contig: str | None = None
) -> list[str]:
    """Record the contig of each ``samtools faidx`` call, failing ``fail_contig``."""
    contigs: list[str] = []
    real_run_command = ref_bases.run_command

    def spy(
        cmd: list[str], *args: Any, stdin: BinaryIO, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        regions = stdin.read().decode().splitlines()
        stdin.seek(0)
        contig = regions[0].rsplit(":", 1)[0]
        assert all(region.rsplit(":", 1)[0] == contig for region in regions)
        contigs.append(contig)
        if contig == fail_contig:
            raise ToolExecutionError(1, cmd, "", "faidx failed")
        return real_run_command(cmd, *args, stdin=stdin, **kwargs)

    monkeypatch.setattr(ref_bases, "run_command", spy)
    return contigs


@pytest.fixture
def three_contig_fasta(tmp_path: Path) -> Path:
    fasta = tmp_path / "GRCh37.fa"
    _write_wrapped_fasta(
        fasta, {"chr1": "ACGT" * 500, "chr2": "GGCC" * 500, "chrX": "TTAA" * 500}
    )
    run_command(["samtools", "faidx", str(fasta)])
    return fasta


def test_fetch_fasta_bases_reads_each_contig_in_one_faidx_call(
    three_contig_fasta: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contigs = _faidx_spy(monkeypatch)
    # Sites far apart stay separate regions but share one call per contig.
    requested = {"1": list(range(1, 2001, 100)), "X": [1, 1000, 2000], "2": [7]}
    bases = fetch_fasta_bases(three_contig_fasta, requested)
    assert sorted(contigs) == ["chr1", "chr2", "chrX"]
    assert len(bases) == 24


def test_fetch_fasta_bases_failed_contig_leaves_only_its_sites_unknown(
    three_contig_fasta: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _faidx_spy(monkeypatch, fail_contig="chr2")
    bases = fetch_fasta_bases(three_contig_fasta, {"1": [1, 2], "2": [1, 2], "X": [3]})
    assert bases == {("1", 1): "A", ("1", 2): "C", ("X", 3): "A"}


def test_m28_large_raw_optional_sex_does_not_abort(tmp_path, reference):
    raw = tmp_path / "large.txt"
    raw.write_text(
        "# Reference build: GRCh37\n# strand: forward\n"
        + "#"
        + "x" * (32 << 20)
        + "\nrs1\t1\t1\tAG\n"
    )
    details = export_raw_vcf(
        raw, tmp_path / "out.vcf.gz", tmp_path / "audit.tsv", ref=str(reference)
    )
    assert details["vcf_sites"] == 1
    assert details["inferred_sex"] == "unknown"


def test_m28_gvcf_otherend_is_not_end(tmp_path, reference):
    from wgsextract_cli.commands.microarray.vcf import _expand_gvcf_targets

    source = tmp_path / "in.vcf"
    source.write_text(
        '##fileformat=VCFv4.2\n##contig=<ID=1,length=100>\n##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n##INFO=<ID=OTHEREND,Number=1,Type=Integer,Description="Other">\n##ALT=<ID=NON_REF,Description="Nonref">\n##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n1\t10\t.\tA\t<NON_REF>\t.\t.\tEND=20\tGT:DP\t0/0:20\n1\t15\t.\tA\t.\t.\t.\tOTHEREND=15\tGT:DP\t0/0:20\n'
    )
    targets = tmp_path / "targets.tsv"
    targets.write_text("1\t15\n1\t16\n")
    output = tmp_path / "out.vcf.gz"
    _expand_gvcf_targets(
        str(source),
        str(output),
        ref_vcf_tab=str(targets),
        ref_fasta=str(reference),
        selection=[],
        outdir=str(tmp_path),
    )
    records = run_command(
        ["bcftools", "view", "-H", str(output)], capture_output=True
    ).stdout.splitlines()
    assert [line.split("\t")[1] for line in records] == ["15", "16"]
    assert records[1] == "1\t16\t.\tA\t.\t.\t.\t.\tGT:DP\t0/0:."
