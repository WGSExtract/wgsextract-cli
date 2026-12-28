"""HIrisPlex-S CSV export against the official header and planted genotypes."""

from __future__ import annotations

import csv
import gzip
import os
import random
import re
import shutil
import struct
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.prepared_data import cacheable_tool
from tests.server_helpers import _serve
from tests.server_helpers import work as work
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast
from wgsextract_cli import api
from wgsextract_cli.api._runtime import CommandFailed
from wgsextract_cli.commands.inspect import InspectParams
from wgsextract_cli.commands.report import hirisplex as export
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.chromosomes import accession_builds, chromosome_accessions
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.hirisplex_panel import PANEL, Marker
from wgsextract_cli.core.microarray import raw_parse
from wgsextract_cli.core.microarray.revisions import (
    Candidate,
    Detection,
    load_catalogue,
)
from wgsextract_cli.core.raw.consensus_codes import encode_consensus_pair
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.operation_specs import find_spec as find

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()

TEMPLATE = Path(__file__).parent / "fixtures/hirisplex/erasmus-template.csv"
with TEMPLATE.open(newline="", encoding="ascii") as _official_template:
    _EXPECTED_HEADER = next(csv.reader(_official_template))
DOSAGES = [str(i % 3) for i in range(1, 42)]
CHR1_LENGTHS = {"hg19": 249250621, "hg38": 248956422, "t2t": 248387328}


def _install_fast_samtools_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route strictly matched read-only ``samtools view -H <bam>`` through libhts."""
    if _pysam is None:
        return
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return
    try:
        samtools_expected = Path(configured).resolve()
    except OSError:
        return

    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        exe = cmd[0] if cmd else None
        env = kwargs.get("env")
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if (
            isinstance(exe, str)
            and isinstance(env, Mapping)
            and isinstance(env.get("PATH"), str)
            and Path(exe).stem.lower() == "samtools"
            and len(cmd) == 4
            and str(cmd[1]) == "view"
            and str(cmd[2]) == "-H"
            and same_cwd
            and compatible_stdin
        ):
            target = str(cmd[3])
            path_env = env["PATH"]
            try:
                located = (
                    shutil.which(exe, path=path_env)
                    if os.sep not in exe and "/" not in exe
                    else exe
                )
                matched = bool(located and Path(located).resolve() == samtools_expected)
            except OSError:
                matched = False
            if (
                matched
                and target != "-"
                and target.lower().endswith(".bam")
                and Path(target).is_file()
            ):
                stdout_text: str | None = None
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        with _pysam.AlignmentFile(target, "rb") as aln:
                            stdout_text = str(aln.header)
                    except (OSError, ValueError):
                        stdout_text = None
                    finally:
                        _pysam.set_verbosity(prev)
                if stdout_text is not None:
                    cmd_list = [str(part) for part in cmd]
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    stdout_target = kwargs.get("stdout")
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stderr_target = None
                    out_stream, out_data = _deliver_stream(
                        stdout_target,
                        stdout_text,
                        text=text,
                        fallback_stream=None,
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target,
                        "",
                        text=text,
                        fallback_stream=None,
                    )
                    return _CompletedProcess(
                        cmd_list,
                        0,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def _fast_htslib_queries(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    if request.node.name != "test_vcf_accepts_legacy_tabix_index_without_record_counts":
        install_fast_htslib_queries(monkeypatch)
    _install_fast_samtools_header(monkeypatch)


def _rows(result):
    assert result.status == "ok", result.to_dict()
    (output,) = result.outputs
    assert output.role == "hirisplex_s_csv"
    with Path(output.path).open(newline="", encoding="ascii") as written:
        header, values = list(csv.reader(written))
    assert header == _EXPECTED_HEADER
    assert len(values) == 42
    assert values[0] == "sample"
    return values[1:]


def _run(source, outdir, **kwargs):
    return api.report.hirisplex_s(
        api.HirisPlexParams(input=source, outdir=outdir, **kwargs)
    )


def _vcf(source: Path, build: str, *, missing: bool = False, joint: bool = True):
    header = [
        "##fileformat=VCFv4.2",
        f"##contig=<ID=chr1,length={CHR1_LENGTHS[build]}>",
        *(
            f"##contig=<ID=chr{c}>"
            for c in sorted({m.chrom for m in PANEL if m.chrom != "1"})
        ),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
        '##FILTER=<ID=Fail,Description="Filtered">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT"
        + ("\tother" if joint else "")
        + "\tpersonal-name",
    ]
    rows = []
    for i, (m, dosage) in enumerate(zip(PANEL, DOSAGES, strict=True)):
        pos, ref = m.position(build), m.reference(build)
        if m.is_insertion:
            # Right-shifted A>AA still describes the same insertion.
            pos, ref, alt = pos + 1, "A", "AA"
            counts = (0, 1)
        else:
            alt = m.other if ref == m.counted else m.counted
            counts = (1, 0) if ref == m.counted else (0, 1)
        if missing and i == 1:
            continue
        gt = (
            f"{counts[0]}|{counts[0]}"
            if dosage == "0"
            else f"{counts[0]}|{counts[1]}"
            if dosage == "1"
            else f"{counts[1]}|{counts[1]}"
        )
        depth = "." if i == 4 else "5" if missing and i == 2 else "24"
        record_filter = "Fail" if missing and i == 3 else "PASS"
        rows.append(
            (
                m.chrom,
                pos,
                f"chr{m.chrom}\t{pos}\t.\t{ref}\t{alt}\t50\t{record_filter}\t.\tGT:DP"
                + ("\t./.:." if joint else "")
                + f"\t{gt}:{depth}",
            )
        )
    source.write_text(
        "\n".join(header + [row[2] for row in sorted(rows)]) + "\n",
        encoding="ascii",
        newline="\n",
    )
    return source


@needs_htslib
@pytest.mark.parametrize("build", ["hg19", "hg38", "t2t"])
def test_vcf_exports_all_41_on_each_assembly(tmp_path, build):
    plain = _vcf(tmp_path / "personal-name.vcf", build)
    source = (
        Path(bgzip_index_fast(plain, tmp_path / "personal-name.vcf.gz"))
        if build == "t2t"
        else plain
    )
    assert _rows(_run(source, tmp_path, sample="personal-name")) == DOSAGES


def _accession_vcf(path, build, *, declared):
    """A VCF named by ``build``'s RefSeq accessions, without contig lengths."""
    names = {
        chrom: next(
            name
            for name in chromosome_accessions(chrom)
            if accession_builds([name]) == {build}
        )
        for chrom in {"1", *(m.chrom for m in PANEL)}
    }
    lines = []
    for line in _vcf(path, build, joint=False).read_text("ascii").splitlines():
        if line.startswith("##contig="):
            if not declared:
                continue
            chrom = re.split("[,>]", line.removeprefix("##contig=<ID=chr"))[0]
            line = f"##contig=<ID={names[chrom]}>"
        elif not line.startswith("#"):
            chrom, _, rest = line.partition("\t")
            line = f"{names[chrom.removeprefix('chr')]}\t{rest}"
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    return path


@needs_htslib
@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("indexed", [True, False])
def test_vcf_accessions_are_never_read_at_another_builds_positions(
    tmp_path, declared, indexed
):
    source = _accession_vcf(tmp_path / "sample.vcf", "hg38", declared=declared)
    if indexed:
        source = Path(bgzip_index_fast(source, tmp_path / "sample.vcf.gz"))
    assert _rows(_run(source, tmp_path / "right", build="GRCh38")) == DOSAGES
    if declared or indexed:
        with pytest.raises(CommandFailed, match="conflicts with input assembly GRCh38"):
            _run(source, tmp_path / "wrong", build="GRCh37")
    else:
        # Nothing names the build before the records are read.
        wrong = _run(source, tmp_path / "wrong", build="GRCh37")
        assert set(_rows(wrong)) == {"NA"}


@needs_htslib
@pytest.mark.parametrize(
    "joint,selected", [(False, False), (True, True), (False, True)]
)
def test_hirisplex_guided_history_keeps_only_unambiguous_source_results(
    tmp_path: Path, work: Path, joint: bool, selected: bool
) -> None:
    source = _vcf(work / "fixture.vcf", "hg38", joint=joint)
    lookup = f"/jobs?{urlencode({'source': str(source)})}"
    with _serve(tmp_path, [work], network="off") as http:
        status, queued = http.request(
            "POST",
            "/ops/report/hirisplex-s",
            {"input": str(source), **({"sample": "personal-name"} if selected else {})},
        )
        assert status == 202, queued
        job_id = queued["id"]
        http.events(job_id)
        status, result = http.request("GET", f"/jobs/{job_id}")
        assert status == 200 and result["status"] == "succeeded", result
        assert result["result"]["metrics"]["vcf_multisample"] is joint
        assert "vcf_sample" not in result["result"]["metrics"]

    with _serve(tmp_path, [work], network="off") as http:
        status, results = http.request("GET", lookup)
        assert status == 200
        assert [job["id"] for job in results["jobs"]] == ([] if selected else [job_id])
        status, result = http.request("GET", f"/jobs/{job_id}")
        assert status == 200 and result["status"] == "succeeded"


def _remove_tabix_record_counts(index: Path) -> None:
    """Emulate an older TBI that has chunks but no per-contig statistics."""
    data = gzip.decompress(index.read_bytes())
    n_ref = struct.unpack_from("<I", data, 4)[0]
    offset = 36 + struct.unpack_from("<I", data, 32)[0]
    legacy = bytearray(data[:offset])
    for _ in range(n_ref):
        n_bin = struct.unpack_from("<I", data, offset)[0]
        offset += 4
        bins = []
        for _ in range(n_bin):
            bin_number, n_chunks = struct.unpack_from("<II", data, offset)
            end = offset + 8 + 16 * n_chunks
            if bin_number != 37450:  # TBI statistics pseudo-bin
                bins.append(data[offset:end])
            offset = end
        legacy.extend(struct.pack("<I", len(bins)) + b"".join(bins))
        end = offset + 4 + 8 * struct.unpack_from("<I", data, offset)[0]
        legacy.extend(data[offset:end])
        offset = end
    index.write_bytes(gzip.compress(legacy + data[offset:]))


@needs_htslib
def test_vcf_ignores_stale_index_without_panel_contigs(tmp_path):
    vcf = Path(bgzip_index_fast(_vcf(tmp_path / "source.vcf", "hg38")))
    other = _small_vcf(
        tmp_path / "other.vcf",
        ["chrUn\t10\t.\tA\tG\t.\tPASS\t.\tGT:DP\t./.:.\t0/1:24"],
        "##contig=<ID=chrUn>",
    )
    index = Path(f"{vcf}.tbi")
    shutil.copyfile(f"{bgzip_index_fast(other)}.tbi", index)
    old = vcf.stat().st_mtime - 60
    os.utime(index, (old, old))
    assert _rows(_run(vcf, tmp_path, sample="personal-name")) == DOSAGES


@needs_htslib
def test_vcf_accepts_legacy_tabix_index_without_record_counts(tmp_path):
    plain = _vcf(tmp_path / "source.vcf", "hg19")
    vcf = Path(bgzip_index_fast(plain))
    index = tmp_path / "source.vcf.gz.tbi"
    _remove_tabix_record_counts(index)
    recorded = index.read_bytes()
    stats = run_command(
        ["bcftools", "index", "-s", vcf], capture_output=True, check=False
    )
    assert stats.returncode != 0
    info = api.inspect.inspect(InspectParams(input=vcf))
    assert "Counts not stored" in info.text
    assert info.details["records"] is None and info.details["present_contigs"]
    assert not any(w.code == "probe_failed" for w in info.warnings)
    assert _rows(_run(vcf, tmp_path, sample="personal-name")) == DOSAGES
    assert index.read_bytes() == recorded


@needs_htslib
def test_vcf_lists_absent_low_depth_and_filtered_separately(tmp_path):
    source = _vcf(tmp_path / "personal-name.vcf", "hg38", missing=True)
    with pytest.raises(api.CommandFailed, match="choose one with --sample"):
        _run(source, tmp_path)
    output = _run(source, tmp_path, sample="personal-name")
    assert _rows(output) == ["1", "NA", "NA", "NA", *DOSAGES[4:]]
    assert output.details["missing_markers"] == ["rs11547464", "rs1805008"]
    assert output.details["low_coverage_markers"] == ["rs885479"]
    assert "WGS Extract makes no prediction" in output.text
    assert "upload the CSV, you send these genotypes to Erasmus MC" in output.text
    with pytest.raises(api.CommandFailed, match="conflicts with input assembly GRCh38"):
        _run(source, tmp_path, sample="personal-name", build="37")


def _small_vcf(path: Path, rows: list[str], *meta: str) -> Path:
    path.write_text(
        "\n".join(
            [
                "##fileformat=VCFv4.2",
                "##contig=<ID=chr1,length=248956422>",
                *meta,
                '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
                '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tother\tselected",
                *rows,
            ]
        )
        + "\n",
        encoding="ascii",
        newline="\n",
    )
    return path


@needs_htslib
@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ("snps-only", "NA"),
        ("unrelated-indel", "NA"),
        ("matching-indel", "0"),
        ("all-sites-span", "0"),
        ("gvcf-block", "0"),
        ("short-gvcf-block", "NA"),
    ],
)
def test_vcf_insertion_zero_requires_matching_alleles_or_explicit_span(
    tmp_path, evidence, expected
):
    pos = 89919342
    if evidence == "snps-only":
        rows = [
            (pos + i, base, "G", ".", "GT:DP", "0/0:24")
            for i, base in enumerate("CAAC")
        ]
    elif evidence == "unrelated-indel":
        rows = [(pos, "C", "CT", ".", "GT:DP", "0/0:24")]
    elif evidence == "matching-indel":
        rows = [(pos + 2, "A", "AA", ".", "GT:DP", "0/0:24")]
    elif evidence == "all-sites-span":
        rows = [(pos, "CAAC", ".", ".", "GT:DP", "0/0:24")]
    else:
        end = pos + (2 if evidence == "short-gvcf-block" else 3)
        rows = [(pos - 2, "G", "<NON_REF>", f"END={end}", "GT:DP:MIN_DP", "0/0:24:15")]
    source = _small_vcf(
        tmp_path / "source.vcf",
        [
            f"chr16\t{p}\t.\t{ref}\t{alt}\t.\tPASS\t{info}\t{fmt}\t./.\t{gt}"
            for p, ref, alt, info, fmt, gt in rows
        ],
        "##contig=<ID=chr16>",
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">',
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">',
    )
    if evidence == "gvcf-block":
        source = Path(bgzip_index_fast(source))
    assert _rows(_run(source, tmp_path, sample="selected"))[0] == expected


@needs_htslib
@pytest.mark.parametrize(
    ("record_filter", "min_depth", "low_coverage"),
    [("PASS", None, False), ("Fail", None, False), ("PASS", 5, True)],
    ids=["no-minimum-depth", "filtered", "measured-low-depth"],
)
def test_gvcf_block_reports_low_coverage_only_for_measured_depth(
    tmp_path, record_filter, min_depth, low_coverage
):
    marker = "rs312262906"
    fmt, gt = ("GT:DP", "0/0:24")
    if min_depth is not None:
        fmt, gt = "GT:DP:MIN_DP", f"0/0:24:{min_depth}"
    source = _small_vcf(
        tmp_path / "source.vcf",
        [
            f"chr16\t89919340\t.\tG\t<NON_REF>\t.\t{record_filter}\tEND=89919345\t{fmt}\t./.\t{gt}"
        ],
        "##contig=<ID=chr16>",
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">',
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">',
        '##FILTER=<ID=Fail,Description="Filtered">',
    )
    result = _run(source, tmp_path, sample="selected")
    assert _rows(result)[0] == "NA"
    assert result.details["low_coverage_markers"] == ([marker] if low_coverage else [])
    assert (marker in result.details["missing_markers"]) == (not low_coverage)
    assert f"Low coverage (<10): {marker if low_coverage else 'none'}" in (
        result.text.splitlines()
    )
    if not low_coverage:
        assert f"Missing/unusable: {marker}," in result.text


@needs_htslib
@pytest.mark.parametrize(
    ("sample", "ft", "expected"),
    [("selected", "LowQual", "NA"), ("selected", ".", "NA"), ("other", "LowQual", "2")],
)
def test_vcf_uses_selected_samples_format_ft(tmp_path, sample, ft, expected):
    source = _small_vcf(
        tmp_path / "filtered.vcf",
        [f"chr16\t89919683\t.\tG\tA\t.\tPASS\t.\tGT:DP:FT\t1/1:24:PASS\t1/1:24:{ft}"],
        "##contig=<ID=chr16>",
        '##FORMAT=<ID=FT,Number=1,Type=String,Description="Genotype filter">',
    )
    assert _rows(_run(source, tmp_path, sample=sample))[1] == expected


@needs_htslib
def test_vcf_repairs_partial_contig_dictionary_before_selecting_records(tmp_path):
    source = _small_vcf(
        tmp_path / "partial.vcf",
        ["chr15\t28120472\t.\tA\tG\t.\tPASS\t.\tGT:DP\t./.:.\t0/0:24"],
    )
    values = dict(
        zip(
            (m.column for m in PANEL),
            _rows(_run(source, tmp_path, sample="selected")),
            strict=True,
        )
    )
    assert {column: dosage for column, dosage in values.items() if dosage != "NA"} == {
        "rs12913832_T": "2",
    }


def test_microarray_requires_matching_rsid_and_coordinate_and_refuses_generic_indel(
    tmp_path,
):
    source = tmp_path / "personal-name.txt.gz"
    with gzip.open(source, "wt", encoding="ascii") as stream:
        stream.write(
            "# 23andMe\n# reference human assembly build 37\n# strand: forward\n# rsid\tchromosome\tposition\tgenotype\n"
        )
        for m, dosage in zip(PANEL, DOSAGES, strict=True):
            pos = m.grch37 + int(m.rsid == "rs11547464")
            gt = m.counted * int(dosage) + m.other * (2 - int(dosage))
            stream.write(
                f"{m.rsid}\t{m.chrom}\t{pos}\t{'ID' if m.is_insertion else gt.lower()}\n"
            )
    output = _run(source, tmp_path)
    assert _rows(output) == ["NA", "NA", *DOSAGES[2:]]
    assert output.details["missing_markers"] == ["rs312262906", "rs11547464"]
    assert output.details["low_coverage_markers"] == []


_PALINDROMIC_GENOTYPES = {
    "rs6119471": "GG",
    "rs1545397": "TT",
    "rs16891982": "CG",
    "rs1805009": "CC",
}
_PALINDROMIC_DOSAGES = {
    "rs6119471": "2",
    "rs1545397": "2",
    "rs16891982": "1",
    "rs1805009": "2",
}


@pytest.mark.parametrize(
    ("vendor_format", "filename", "header", "row_fmt"),
    [
        (
            "23andMe",
            "23andme.txt",
            "# This data file generated by 23andMe\n"
            "# oriented with respect to the plus strand on the human reference sequence\n"
            "# reference human assembly build 37\n"
            "# rsid\tchromosome\tposition\tgenotype\n",
            "{rsid}\t{chrom}\t{pos}\t{gt}\n",
        ),
        (
            "AncestryDNA",
            "ancestry.txt",
            "#AncestryDNA raw data download\n"
            "#Data was collected using AncestryDNA array version: V2.0\n"
            "#Human reference assembly build 37; forward (+) strand.\n"
            "rsid\tchromosome\tposition\tallele1\tallele2\n",
            "{rsid}\t{chrom}\t{pos}\t{a1}\t{a2}\n",
        ),
        (
            "FamilyTreeDNA",
            "ftdna.csv",
            "# FamilyTreeDNA raw data export\n"
            "# reference human assembly build 37\n"
            "RSID,CHROMOSOME,POSITION,RESULT\n",
            '"{rsid}","{chrom}","{pos}","{gt}"\n',
        ),
        (
            "MyHeritage",
            "myheritage.csv",
            "##fileformat=MyHeritage\n"
            "##format=MHv1.0\n"
            "##reference=build37\n"
            "# MyHeritage DNA raw data.\n"
            "RSID,CHROMOSOME,POSITION,RESULT\n",
            '"{rsid}","{chrom}","{pos}","{gt}"\n',
        ),
    ],
    ids=["23andMe", "AncestryDNA", "FamilyTreeDNA", "MyHeritage"],
)
def test_microarray_palindromic_markers_preserved_for_commercial_formats(
    tmp_path, vendor_format, filename, header, row_fmt
):
    source = tmp_path / filename
    rows = "".join(
        row_fmt.format(
            rsid=m.rsid,
            chrom=m.chrom,
            pos=m.grch37,
            gt=_PALINDROMIC_GENOTYPES[m.rsid],
            a1=_PALINDROMIC_GENOTYPES[m.rsid][0],
            a2=_PALINDROMIC_GENOTYPES[m.rsid][1],
        )
        for m in PANEL
        if m.rsid in _PALINDROMIC_GENOTYPES
    )
    source.write_text(header + rows, encoding="ascii")
    result = _run(source, tmp_path)
    values = dict(zip((m.rsid for m in PANEL), _rows(result), strict=True))
    assert {rsid: values[rsid] for rsid in _PALINDROMIC_GENOTYPES} == (
        _PALINDROMIC_DOSAGES
    ), vendor_format
    assert "Microarray strand unknown for:" not in result.text
    assert not any(w.code == "hirisplex_unknown_strand" for w in result.warnings)


def test_microarray_palindromic_markers_preserved_for_headerless_ftdna_revision(
    tmp_path, monkeypatch
):
    source = tmp_path / "ftdna_headerless.csv"
    rows = "".join(
        f'"{m.rsid}","{m.chrom}","{m.grch37}","{_PALINDROMIC_GENOTYPES[m.rsid]}"\n'
        for m in PANEL
        if m.rsid in _PALINDROMIC_GENOTYPES
    )
    source.write_text("RSID,CHROMOSOME,POSITION,RESULT\n" + rows, encoding="ascii")
    ftdna_rev = next(
        rev
        for rev in load_catalogue()
        if rev.vendor == "FamilyTreeDNA" and rev.build == "GRCh37"
    )
    monkeypatch.setattr(
        raw_parse,
        "detect",
        lambda export_info, template_roots=(): Detection(
            export_info, (Candidate(ftdna_rev, 1.0, True, "exact"),), False
        ),
    )
    result = _run(source, tmp_path)
    values = dict(zip((m.rsid for m in PANEL), _rows(result), strict=True))
    assert {
        rsid: values[rsid] for rsid in _PALINDROMIC_GENOTYPES
    } == _PALINDROMIC_DOSAGES
    assert "Microarray strand unknown for:" not in result.text
    assert not any(w.code == "hirisplex_unknown_strand" for w in result.warnings)


@pytest.mark.parametrize(
    ("header", "preserved"),
    [
        (
            "# reference human assembly build 37\n"
            "# rsid\tchromosome\tposition\tgenotype\n",
            False,
        ),
        (
            "# reference human assembly build 37\n"
            "# strand: forward\n"
            "# rsid\tchromosome\tposition\tgenotype\n",
            True,
        ),
        (
            "# reference human assembly build 37; plus strand.\n"
            "# rsid\tchromosome\tposition\tgenotype\n",
            True,
        ),
        (
            "# 23andMe\n"
            "# reference human assembly build 37\n"
            "# strand: reverse\n"
            "# rsid\tchromosome\tposition\tgenotype\n",
            False,
        ),
        (
            "# reference human assembly build 37\n"
            "# reverse strand\n"
            "# rsid\tchromosome\tposition\tgenotype\n",
            False,
        ),
    ],
    ids=[
        "generic-unknown-strand",
        "generic-explicit-forward",
        "generic-plus-strand-comment",
        "vendor-explicit-reverse-override",
        "generic-reverse-comment",
    ],
)
def test_microarray_palindromic_markers_require_known_forward_strand(
    tmp_path, header, preserved
):
    source = tmp_path / "strand.txt"
    genotypes = {
        **_PALINDROMIC_GENOTYPES,
        "rs6119471": "GG" if preserved else "CC",
    }
    source.write_text(
        header
        + "".join(
            f"{m.rsid}\t{m.chrom}\t{m.grch37}\t{genotypes[m.rsid]}\n"
            for m in PANEL
            if m.rsid in genotypes
        ),
        encoding="ascii",
    )
    result = _run(source, tmp_path)
    values = dict(zip((m.rsid for m in PANEL), _rows(result), strict=True))
    assert {rsid: values[rsid] for rsid in genotypes} == (
        _PALINDROMIC_DOSAGES if preserved else dict.fromkeys(genotypes, "NA")
    )
    assert ("Microarray strand unknown for:" in result.text) is not preserved
    if not preserved:
        assert (
            "Microarray strand unknown for: rs1545397, rs16891982, rs1805009, rs6119471."
            in result.text
        )


@pytest.fixture(scope="module")
def _mini_panel_data() -> tuple[tuple[Marker, ...], str]:
    # Keep all allele pairs and the non-SNV context; move the sites close
    # enough together to use a tiny FASTA and real BAM/CRAM/FAIDX tools.
    rng = random.Random(2169)
    sequence = list(rng.choices("ACGT", k=41 * 120 + 60))
    projected: list[Marker] = []
    for i, m in enumerate(PANEL):
        pos = 120 * i + 60
        ref = m.reference("hg38")
        sequence[pos - 1 : pos - 1 + len(ref)] = ref
        projected.append(m._replace(chrom="16", grch38=pos))
    return tuple(projected), "".join(sequence)


@pytest.fixture
def mini_panel(
    monkeypatch: pytest.MonkeyPatch,
    _mini_panel_data: tuple[tuple[Marker, ...], str],
) -> tuple[list[Marker], str]:
    projected, sequence = _mini_panel_data
    monkeypatch.setattr(export, "PANEL", projected)
    return list(projected), sequence


@pytest.fixture(scope="module")
def _mini_panel_ref_template(
    tmp_path_factory: pytest.TempPathFactory,
    _mini_panel_data: tuple[tuple[Marker, ...], str],
) -> Path:
    _, reference = _mini_panel_data
    root = tmp_path_factory.mktemp("hirisplex-mini-ref")
    fasta = root / "reference.fa"
    if _pysam is not None:
        fasta.write_bytes(f">chr16\n{reference}\n".encode("ascii"))
        _pysam.faidx(str(fasta))
        return fasta
    return write_fasta(fasta, {"chr16": reference})


@pytest.fixture
def mini_panel_ref(tmp_path: Path, _mini_panel_ref_template: Path) -> Path:
    dest = tmp_path / "reference.fa"
    shutil.copy2(_mini_panel_ref_template, dest)
    shutil.copy2(f"{_mini_panel_ref_template}.fai", f"{dest}.fai")
    return dest


@pytest.mark.parametrize(
    ("modifier", "inserted", "insertion_dosage"),
    [
        (" [anchor_alleles=C,CA]", "B", "1"),
        ("", "B", "1"),
        ("", "A", "2"),
        ("", "RW", "NA"),  # AA/GT or AT/GA; neither resolves to the target alleles.
    ],
)
def test_cfasta_exports_snvs_and_sequence_defined_insertion(
    tmp_path, mini_panel, modifier, inserted, insertion_dosage
):
    panel, reference = mini_panel
    sequence = list(reference)
    for m, copies in zip(panel, DOSAGES, strict=True):
        if m.is_insertion:
            sequence[m.grch38 - 1] = "c"
        else:
            sequence[m.grch38 - 1] = encode_consensus_pair(
                m.counted if copies != "0" else m.other,
                m.counted if copies == "2" else m.other,
            )
    fasta = tmp_path / "personal-name.cfa"
    header = ">chr16 [reference=hg38]\n"
    insertion_header = f">chr16_60{modifier}\n"
    fasta.write_text(
        header + "".join(sequence) + "\n" + insertion_header + inserted + "\n",
        encoding="ascii",
        newline="\n",
    )
    length = len(sequence)
    insertion_offset = len(header) + length + 1 + len(insertion_header)
    insertion_length = len(inserted)
    Path(str(fasta) + ".fai").write_text(
        f"chr16\t{length}\t{len(header)}\t{length}\t{length + 1}\n"
        f"chr16_60\t{insertion_length}\t{insertion_offset}\t{insertion_length}\t{insertion_length + 1}\n",
        encoding="ascii",
    )
    assert _rows(_run(fasta, tmp_path)) == [insertion_dosage, *DOSAGES[1:]]


def _write_alignment(tmp_path, fmt, ref, reference, lines):
    header = ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr16\tLN:{len(reference)}"]
    source = tmp_path / f"personal-name.{fmt}"
    if fmt == "bam" and _pysam is not None:
        aln_header = _pysam.AlignmentHeader.from_text("\n".join(header) + "\n")
        with _pysam.AlignmentFile(str(source), "wb", header=aln_header) as out:
            for line in lines:
                out.write(_pysam.AlignedSegment.fromstring(line, out.header))
        _pysam.index(str(source))
        return source
    sam = tmp_path / "personal-name.sam"
    sam.write_text("\n".join(header + lines) + "\n", encoding="ascii", newline="\n")
    run_command(
        [
            "samtools",
            "view",
            "-C" if fmt == "cram" else "-b",
            "-T",
            ref,
            "-o",
            source,
            sam,
        ]
    )
    run_command(["samtools", "index", source])
    return source


@pytest.fixture(scope="module")
def _min_dp_cap_bam_template(
    tmp_path_factory: pytest.TempPathFactory,
    _mini_panel_data: tuple[tuple[Marker, ...], str],
    _mini_panel_ref_template: Path,
) -> Path:
    panel, reference = _mini_panel_data
    root = tmp_path_factory.mktemp("hirisplex-min-dp-cap")
    pos = panel[1].grch38
    start = pos - 10
    read = reference[start - 1 : start + 20]
    lines = [
        f"read_{i}\t0\tchr16\t{start}\t60\t21M\t*\t0\t0\t{read}\t{'I' * 21}"
        for i in range(260)
    ]
    return _write_alignment(root, "bam", _mini_panel_ref_template, reference, lines)


@needs_htslib
@pytest.mark.parametrize("fmt", ["bam", "cram"])
def test_alignment_calls_all_41_at_target_sites(
    tmp_path, mini_panel, mini_panel_ref, fmt
):
    panel, reference = mini_panel
    ref = mini_panel_ref
    lines = []
    for m, copies in zip(panel, DOSAGES, strict=True):
        pos = m.grch38
        start = pos - 20
        read = reference[start - 1 : start - 1 + 42]
        for i in range(30):
            allele = m.counted if i < int(copies) * 15 else m.other
            if m.is_insertion:
                seq = read[:21] + allele + read[21:]
                cigar = "21M1I21M" if allele else "42M"
            else:
                seq = read[:20] + allele + read[21:]
                cigar = "42M"
            qual = "I" * len(seq)
            lines.append(
                f"{m.rsid}_{i}\t{16 if i % 2 else 0}\tchr16\t{start}\t60\t{cigar}\t*\t0\t0\t{seq}\t{qual}"
            )
    source = _write_alignment(tmp_path, fmt, ref, reference, lines)
    assert _rows(_run(source, tmp_path, ref=ref, build="38")) == DOSAGES
    low_depth = _run(source, tmp_path / "strict-depth", ref=ref, build="38", min_dp=31)
    assert _rows(low_depth) == ["NA"] * 41
    assert low_depth.details["low_coverage_markers"] == [m.rsid for m in PANEL]


@needs_htslib
@pytest.mark.parametrize("span", [False, True])
def test_alignment_insertion_reference_needs_usable_spanning_reads(
    tmp_path, mini_panel, mini_panel_ref, span
):
    panel, reference = mini_panel
    ref = mini_panel_ref
    pos = panel[0].grch38
    # Both halves have ample depth. Half-read pairs alone cannot determine
    # the length of the repeat, even at high per-base DP and GQ.
    intervals = [(pos - 10, 24)] if span else [(pos - 10, 12), (pos + 2, 12)]
    lines = [
        f"read_{start}_{i}\t0\tchr16\t{start}\t60\t{length}M\t*\t0\t0\t"
        f"{reference[start - 1 : start + length - 1]}\t{'I' * length}"
        for start, length in intervals
        for i in range(30)
    ]
    bam = _write_alignment(tmp_path, "bam", ref, reference, lines)
    assert _rows(_run(bam, tmp_path, ref=ref, build="38"))[0] == ("0" if span else "NA")


@needs_htslib
@pytest.mark.parametrize(("min_dp", "expected"), [(250, "0"), (251, None)])
def test_alignment_min_dp_cap(
    tmp_path,
    mini_panel,
    mini_panel_ref,
    _min_dp_cap_bam_template,
    min_dp,
    expected,
):
    del mini_panel
    ref = mini_panel_ref
    bam = tmp_path / "personal-name.bam"
    shutil.copy2(_min_dp_cap_bam_template, bam)
    shutil.copy2(f"{_min_dp_cap_bam_template}.bai", f"{bam}.bai")
    if expected is None:
        with pytest.raises(
            api.CommandFailed, match="--min-dp cannot exceed 250 for BAM/CRAM"
        ):
            _run(bam, tmp_path, ref=ref, build="38", min_dp=min_dp)
    else:
        assert (
            _rows(_run(bam, tmp_path, ref=ref, build="38", min_dp=min_dp))[1]
            == expected
        )


@needs_htslib
@pytest.mark.parametrize(
    ("alt_reads", "base_quality", "expected"),
    [(8, 20, "NA"), (8, 40, "1"), (1, 13, "NA")],
)
def test_alignment_filters_genotype_quality_even_at_sufficient_depth(
    tmp_path, mini_panel, mini_panel_ref, alt_reads, base_quality, expected
):
    panel, reference = mini_panel
    ref = mini_panel_ref
    marker = panel[1]
    start = marker.grch38 - 10
    read = reference[start - 1 : start + 20]
    alt = read[:10] + marker.counted + read[11:]
    # At DP 10, 8 ALT reads give GQ 7 at BQ 20 and GQ 46 at BQ 40.
    # The 1 ALT reference call has no GQ and must fail on its PL gap.
    qualities = "I" * 10 + chr(33 + base_quality) + "I" * 10
    lines = [
        f"read_{i}\t{16 if i % 2 else 0}\tchr16\t{start}\t60\t21M\t*\t0\t0\t{alt if i < alt_reads else read}\t{qualities}"
        for i in range(10)
    ]
    bam = _write_alignment(tmp_path, "bam", ref, reference, lines)
    result = _run(bam, tmp_path, ref=ref, build="38")
    assert _rows(result)[1] == expected
    assert result.details["low_coverage_markers"] == []


def test_server_exposes_the_local_operation_and_disclosure():
    op = find("report/hirisplex-s")
    assert op.kind == "job"
    assert op.params is api.HirisPlexParams
    assert op.schema()["required"] == ["input"]
    assert "download" not in op.schema()["properties"]
    assert (
        "Uploading the CSV yourself sends these genotypes to Erasmus MC" in op.summary
    )


@needs_htslib
def test_grch38_counts_genomic_allele_not_header_suffix_or_vcf_alt(tmp_path):
    source = tmp_path / "assay-orientation.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        "##assembly=GRCh38\n"
        "##contig=<ID=5>\n##contig=<ID=15>\n##contig=<ID=16>\n##contig=<ID=20>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tinput\n"
        "5\t33951588\trs16891982\tC\tG\t.\tPASS\t.\tGT\t0/0\n"
        "15\t28042975\trs1470608\tG\tA,T\t.\tPASS\t.\tGT\t0/2\n"
        "15\t28120472\trs12913832\tA\tG\t.\tPASS\t.\tGT\t0/0\n"
        "16\t89919746\trs885479\tG\tA,T\t.\tPASS\t.\tGT\t1/1\n"
        "20\t34197406\trs6119471\tC\tG\t.\tPASS\t.\tGT\t1/1\n",
        encoding="ascii",
    )
    result = _run(source, tmp_path)
    values = dict(zip((m.column for m in PANEL), _rows(result), strict=True))
    assert {column: dosage for column, dosage in values.items() if dosage != "NA"} == {
        "rs16891982_C": "2",
        "rs1470608_A": "1",
        "rs12913832_T": "2",
        "rs885479_T": "2",
        "rs6119471_C": "2",
    }
