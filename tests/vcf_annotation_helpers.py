"""Shared synthetic VCF and score-table builders for VCF annotation tests."""

from __future__ import annotations

from pathlib import Path

from tests.vcf_pipeline_helpers import (
    fast_bgzip,
    fast_bgzip_index_text,
    query_vcf_colon_format,
)

# chr1's length identifies the build of a VCF to the reference library.
HG38_CHR1 = 248956422
HG19_CHR1 = 249250621

INFO_HEADERS = {
    "CLNSIG": '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="s">',
    "OLD_MULTIALLELIC": '##INFO=<ID=OLD_MULTIALLELIC,Number=1,Type=String,Description="Original record">',
    "CLNDN": '##INFO=<ID=CLNDN,Number=.,Type=String,Description="d">',
    "SpliceAI": '##INFO=<ID=SpliceAI,Number=.,Type=String,Description="s">',
    "AF": '##INFO=<ID=AF,Number=A,Type=Float,Description="f">',
    "PHARMGKB": '##INFO=<ID=PHARMGKB,Number=.,Type=String,Description="p">',
    "REVEL": '##INFO=<ID=REVEL,Number=1,Type=Float,Description="r">',
    "PHYLOP": '##INFO=<ID=PHYLOP,Number=1,Type=Float,Description="p">',
    "am_pathogenicity": '##INFO=<ID=am_pathogenicity,Number=1,Type=Float,Description="a">',
    "am_class": '##INFO=<ID=am_class,Number=1,Type=String,Description="c">',
}

SAMPLE_ROWS = [
    "100 snv C T . PASS . GT 0/1",
    "200 diffalt A G . PASS . GT 0/1",
    "300 block G <NON_REF> . PASS END=310 GT 0/0",
    "400 del CA C . PASS . GT 1/1",
]

AM_HEADER = (
    "# Copyright 2023 DeepMind Technologies Limited\n"
    "#CHROM\tPOS\tREF\tALT\tgenome\tuniprot_id\ttranscript_id\tprotein_variant\t"
    "am_pathogenicity\tam_class"
)

REVEL_HEADER = "#Chr\tStart\tEnd\tRef\tAlt\tREVEL"


def _bgzip(path: Path, text: str) -> str:
    """bgzip text to path (no index)."""
    return fast_bgzip(path, text)


def _vcf(
    path: Path,
    rows: list[str],
    contig: str = "chr1",
    length: int = HG38_CHR1,
    info: tuple[str, ...] = (),
    reference: str | None = None,
) -> str:
    """A bgzipped, indexed one-sample VCF; rows are tab-joined from spaces."""
    text = (
        "##fileformat=VCFv4.2\n"
        + (f"##reference={reference}\n" if reference else "")
        + f"##contig=<ID={contig},length={length}>\n"
        '##INFO=<ID=END,Number=1,Type=Integer,Description="e">\n'
        + "".join(INFO_HEADERS[tag] + "\n" for tag in info)
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(f"{contig}\t" + "\t".join(r.split()) + "\n" for r in rows)
    )
    return fast_bgzip_index_text(path, text)


def _tsv(path: Path, header: str, rows: list[str]) -> str:
    """A bgzipped (not indexed) TSV; rows are tab-joined from spaces."""
    lines = [header, *("\t".join(r.split()) for r in rows)]
    return _bgzip(path, "\n".join(lines) + "\n")


def _query(vcf: str | Path, fmt: str = "%ID:%INFO\n") -> list[str]:
    return query_vcf_colon_format(vcf, fmt)


def _sample(tmp_path: Path, rows: list[str], **kwargs: object) -> str:
    sample_dir = tmp_path / "in"
    sample_dir.mkdir(exist_ok=True)
    return _vcf(sample_dir / "sample.vcf.gz", rows, **kwargs)  # type: ignore[arg-type]
