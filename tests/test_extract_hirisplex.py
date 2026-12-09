"""HIrisPlex-S CSV export against the official header and planted genotypes."""

from __future__ import annotations

import csv
import gzip
import random
import struct
from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_htslib, write_fasta
from wgsextract_cli import api
from wgsextract_cli.commands import _extract_hirisplex as export
from wgsextract_cli.core.hirisplex_panel import PANEL, Marker
from wgsextract_cli.core.raw.diploid_codes import encode_diploid_pair
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.operations import find

TEMPLATE = Path(__file__).parent / "fixtures/hirisplex/erasmus-template.csv"
DOSAGES = [str(i % 3) for i in range(1, 42)]
CHR1_LENGTHS = {"hg19": 249250621, "hg38": 248956422, "t2t": 248387328}


def _rows(result):
    assert result.status == "ok", result.to_dict()
    (output,) = result.outputs
    assert output.role == "hirisplex_s_csv"
    with TEMPLATE.open(newline="", encoding="ascii") as official:
        expected_header = next(csv.reader(official))
    with Path(output.path).open(newline="", encoding="ascii") as written:
        header, values = list(csv.reader(written))
    assert header == expected_header
    assert len(values) == 42
    assert values[0] == "sample"
    return values[1:]


def _run(source, outdir, **kwargs):
    return api.extract.hirisplex_s(
        api.HirisPlexParams(input=source, outdir=outdir, **kwargs)
    )


def _vcf(source: Path, build: str, *, missing: bool = False):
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
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tother\tpersonal-name",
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
                f"chr{m.chrom}\t{pos}\t.\t{ref}\t{alt}\t50\t{record_filter}\t.\tGT:DP\t./.:.\t{gt}:{depth}",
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
        Path(bgzip_index(plain, tmp_path / "personal-name.vcf.gz"))
        if build == "t2t"
        else plain
    )
    assert _rows(_run(source, tmp_path, sample="personal-name")) == DOSAGES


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
def test_vcf_accepts_legacy_tabix_index_without_record_counts(tmp_path):
    plain = _vcf(tmp_path / "source.vcf", "hg19")
    vcf = Path(bgzip_index(plain))
    index = tmp_path / "source.vcf.gz.tbi"
    _remove_tabix_record_counts(index)
    recorded = index.read_bytes()
    stats = run_command(
        ["bcftools", "index", "-s", vcf], capture_output=True, check=False
    )
    assert stats.returncode != 0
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


def test_microarray_requires_matching_rsid_and_coordinate_and_refuses_generic_indel(
    tmp_path,
):
    source = tmp_path / "personal-name.txt.gz"
    with gzip.open(source, "wt", encoding="ascii") as stream:
        stream.write(
            "# 23andMe\n# reference human assembly build 37\n# rsid\tchromosome\tposition\tgenotype\n"
        )
        for m, dosage in zip(PANEL, DOSAGES, strict=True):
            pos = m.grch37 + int(m.rsid == "rs11547464")
            gt = m.counted * int(dosage) + m.other * (2 - int(dosage))
            stream.write(
                f"{m.rsid}\t{m.chrom}\t{pos}\t{'ID' if m.is_insertion else gt}\n"
            )
    output = _run(source, tmp_path)
    assert _rows(output) == ["NA", "NA", *DOSAGES[2:]]
    assert output.details["missing_markers"] == ["rs312262906", "rs11547464"]
    assert output.details["low_coverage_markers"] == []


@pytest.fixture
def mini_panel(monkeypatch):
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
    monkeypatch.setattr(export, "PANEL", tuple(projected))
    return projected, "".join(sequence)


def test_dfasta_exports_snvs_and_sequence_defined_insertion(tmp_path, mini_panel):
    panel, reference = mini_panel
    sequence = list(reference)
    for m, copies in zip(panel, DOSAGES, strict=True):
        if m.is_insertion:
            sequence[m.grch38 - 1] = "c"
        else:
            sequence[m.grch38 - 1] = encode_diploid_pair(
                m.counted if copies != "0" else m.other,
                m.counted if copies == "2" else m.other,
            )
    fasta = tmp_path / "personal-name.dfna"
    header = ">chr16 [reference=hg38]\n"
    insertion_header = ">chr16_60 [anchor_alleles=C,CA]\n"
    fasta.write_text(
        header + "".join(sequence) + "\n" + insertion_header + "B\n",
        encoding="ascii",
        newline="\n",
    )
    length = len(sequence)
    insertion_offset = len(header) + length + 1 + len(insertion_header)
    Path(str(fasta) + ".fai").write_text(
        f"chr16\t{length}\t{len(header)}\t{length}\t{length + 1}\nchr16_60\t1\t{insertion_offset}\t1\t2\n",
        encoding="ascii",
    )
    assert _rows(_run(fasta, tmp_path)) == DOSAGES


@needs_htslib
@pytest.mark.parametrize("fmt", ["bam", "cram"])
def test_alignment_calls_all_41_at_target_sites(tmp_path, mini_panel, fmt):
    panel, reference = mini_panel
    ref = write_fasta(tmp_path / "reference.fa", {"chr16": reference})
    sam = tmp_path / "personal-name.sam"
    lines = ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr16\tLN:{len(reference)}"]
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
    sam.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    source = tmp_path / f"personal-name.{fmt}"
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
    assert _rows(_run(source, tmp_path, ref=ref, build="38")) == DOSAGES
    low_depth = _run(source, tmp_path / "strict-depth", ref=ref, build="38", min_dp=31)
    assert _rows(low_depth) == ["NA"] * 41
    assert low_depth.details["low_coverage_markers"] == [m.rsid for m in PANEL]


def test_server_exposes_the_local_operation_and_disclosure():
    op = find("extract/hirisplex-s")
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
