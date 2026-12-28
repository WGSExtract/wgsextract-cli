"""Stage 5 tests: lineage (mt, y, y-private) and ancestry (admixture, relate, roh) on cFASTA (#2324)."""

from __future__ import annotations

import csv
import gzip
import json
import random
import struct
import zlib
from pathlib import Path

import jsonschema
import pytest

from tests.ancestry_helpers import build as build_ancestry_fixture
from tests.ancestry_helpers import calls_vcf as ancestry_calls_vcf
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.haplogrep_helpers import mini_tree as mini_tree
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.test_lineage_haplogroups import _calls as haplogrep_calls
from tests.test_lineage_haplogroups import _haplogrep as fake_haplogrep
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import bgzip_index_fast as bgzip_index
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import relate as relate_cmd
from wgsextract_cli.commands.ancestry._cfasta_relate import prepare_cfasta_somalier_vcf
from wgsextract_cli.core import ancestry_reference
from wgsextract_cli.core.panel import load_annotations
from wgsextract_cli.core.quick_sex import detect_sex
from wgsextract_cli.core.raw.consensus_codes import CONSENSUS_FASTA_FORMAT_VERSION
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM_MD5,
    RCRS_MD5,
    pinned_sequences,
)

pytestmark = needs_htslib

ROH_SCHEMA = (
    Path(__file__).parents[1]
    / "src/wgsextract_cli/assets/schemas/wgsextract.roh.1.schema.json"
)


@pytest.fixture(autouse=True)
def _fast_cfasta_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    install_cached_build_parser(monkeypatch)


def _bgzf_block(data: bytes) -> bytes:
    """Encode a single RFC 1952 BGZF block (<= 65,280 uncompressed bytes)."""
    comp = zlib.compressobj(level=1, method=zlib.DEFLATED, wbits=-zlib.MAX_WBITS)
    cdata = comp.compress(data) + comp.flush()
    bsize = 18 + len(cdata) + 8
    header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize - 1)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return header + cdata + trailer


_BGZF_EOF = _bgzf_block(b"")


def _wrap80(chunk: bytes) -> bytes:
    n = len(chunk)
    if n <= 80:
        return chunk + b"\n"
    return b"\n".join(chunk[i : i + 80] for i in range(0, n, 80)) + b"\n"


def _write_indexed_cfa(
    path: Path,
    contigs: dict[str, str | bytes | bytearray],
    *,
    sample: str = "SAMPLE1",
    reference: str | None = None,
    md5s: dict[str, str] | None = None,
    compress: bool = True,
) -> Path:
    """Write a compliant ``.cfa`` or bgzipped ``.cfa.gz`` with ``.fai`` (+ ``.gzi``)."""
    target = (
        path
        if compress
        else (path.with_suffix("") if path.name.endswith(".gz") else path)
    )
    fai_lines: list[str] = []
    if not compress:
        uncomp_off = 0
        with target.open("wb") as fh:
            for idx, (name, raw_seq) in enumerate(contigs.items()):
                seq = (
                    raw_seq.encode("ascii")
                    if isinstance(raw_seq, str)
                    else bytes(raw_seq)
                )
                tags = [f"[LN={len(seq)}]"]
                if md5s and name in md5s:
                    tags.append(f"[M5={md5s[name]}]")
                if idx == 0:
                    tags.insert(0, f"[format={CONSENSUS_FASTA_FORMAT_VERSION}]")
                    tags.insert(1, "[assembly_type=diploid]")
                    tags.insert(2, f"[name={sample}]")
                    if reference:
                        tags.insert(3, f"[reference={reference}]")
                hdr = f">{name} {' '.join(tags)}\n".encode("ascii")
                fh.write(hdr)
                uncomp_off += len(hdr)
                lb = min(80, len(seq))
                fai_lines.append(f"{name}\t{len(seq)}\t{uncomp_off}\t{lb}\t{lb + 1}\n")
                for start in range(0, len(seq), 64_000):
                    wrapped = _wrap80(seq[start : start + 64_000])
                    fh.write(wrapped)
                    uncomp_off += len(wrapped)
        Path(f"{target}.fai").write_bytes("".join(fai_lines).encode("ascii"))
        return target

    gzi_entries: list[tuple[int, int]] = []
    block_cache: dict[bytes, tuple[bytes, int]] = {}
    comp_off = 0
    uncomp_off = 0
    first_block = True

    with target.open("wb") as fh:

        def _emit_raw(raw: bytes) -> None:
            nonlocal comp_off, uncomp_off, first_block
            if not raw:
                return
            if not first_block:
                gzi_entries.append((comp_off, uncomp_off))
            first_block = False
            blk = _bgzf_block(raw)
            fh.write(blk)
            comp_off += len(blk)
            uncomp_off += len(raw)

        def _emit_seq_chunk(chunk: bytes) -> None:
            nonlocal comp_off, uncomp_off, first_block
            cached = block_cache.get(chunk)
            if cached is None:
                raw = _wrap80(chunk)
                blk = _bgzf_block(raw)
                cached = (blk, len(raw))
                if len(block_cache) < 64:
                    block_cache[chunk] = cached
            blk, raw_len = cached
            if not first_block:
                gzi_entries.append((comp_off, uncomp_off))
            first_block = False
            fh.write(blk)
            comp_off += len(blk)
            uncomp_off += raw_len

        for idx, (name, raw_seq) in enumerate(contigs.items()):
            seq_mv = memoryview(
                raw_seq.encode("ascii") if isinstance(raw_seq, str) else raw_seq
            )
            tags = [f"[LN={len(seq_mv)}]"]
            if md5s and name in md5s:
                tags.append(f"[M5={md5s[name]}]")
            if idx == 0:
                tags.insert(0, f"[format={CONSENSUS_FASTA_FORMAT_VERSION}]")
                tags.insert(1, "[assembly_type=diploid]")
                tags.insert(2, f"[name={sample}]")
                if reference:
                    tags.insert(3, f"[reference={reference}]")
            hdr = f">{name} {' '.join(tags)}\n".encode("ascii")
            _emit_raw(hdr)
            lb = min(80, len(seq_mv))
            fai_lines.append(f"{name}\t{len(seq_mv)}\t{uncomp_off}\t{lb}\t{lb + 1}\n")
            for start in range(0, len(seq_mv), 64_000):
                _emit_seq_chunk(bytes(seq_mv[start : start + 64_000]))

        fh.write(_BGZF_EOF)

    Path(f"{target}.fai").write_bytes("".join(fai_lines).encode("ascii"))
    with Path(f"{target}.gzi").open("wb") as gfh:
        gfh.write(struct.pack("<Q", len(gzi_entries)))
        for co, uo in gzi_entries:
            gfh.write(struct.pack("<QQ", co, uo))
    return target


def test_quick_sex_detects_male_and_female_cfasta(tmp_path: Path):
    """Bounded non-PAR sex screening identifies Male and Female .cfa files."""
    # Small unindexed plain .cfa files exercise the bounded streaming branch.
    male_path = tmp_path / "male.cfa"
    male_path.write_text(
        f">chrX [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=M]\n"
        + ("A" * 2000)
        + "\n>chrY\n"
        + ("G" * 500)
        + "\n",
        encoding="utf-8",
    )
    male = detect_sex(male_path)
    assert male.value == "Male"
    assert male.confidence == "medium"

    female_path = tmp_path / "female.cfa"
    female_path.write_text(
        f">chrX [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=F]\n"
        + ("A" * 1950 + "R" * 50)
        + "\n>chrY\n"
        + ("N" * 500)
        + "\n",
        encoding="utf-8",
    )
    female = detect_sex(female_path)
    assert female.value == "Female"
    assert female.confidence == "medium"


@pytest.mark.usefixtures("mini_tree")
def test_lineage_mt_cfasta_matches_vcf_rcrs_and_chm13(tmp_path: Path):
    """lineage mt on .cfa.gz matches VCF on both rCRS and CHM13v2.0 chrM without --ref."""
    rcrs, chm13 = pinned_sequences()
    tool = fake_haplogrep(tmp_path)

    rcrs_muts = {
        73: "G",
        263: "G",
        750: "G",
        1438: "G",
        2706: "G",
        10208: "C",
    }
    rcrs_chars = list(rcrs)
    for pos1, alt in rcrs_muts.items():
        rcrs_chars[pos1 - 1] = alt
    cfa_rcrs = _write_indexed_cfa(
        tmp_path / "sample_rcrs.cfa.gz",
        {"chrM": "".join(rcrs_chars)},
        sample="MT_SAMPLE",
        md5s={"chrM": RCRS_MD5},
    )

    vcf_rcrs = tmp_path / "sample_rcrs.vcf"
    vcf_lines = [
        "##fileformat=VCFv4.2",
        f"##contig=<ID=chrM,length=16569,md5={RCRS_MD5}>",
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tMT_SAMPLE",
    ]
    for pos1, alt in sorted(rcrs_muts.items()):
        vcf_lines.append(f"chrM\t{pos1}\t.\t{rcrs[pos1 - 1]}\t{alt}\t.\tPASS\t.\tGT\t1")
    vcf_rcrs.write_text("\n".join(vcf_lines) + "\n", encoding="utf-8")
    vcf_rcrs_gz = bgzip_index(vcf_rcrs)

    res_vcf = api.lineage.mt(
        api.LineageMtParams(
            input=vcf_rcrs_gz, outdir=tmp_path / "mt_vcf", haplogrep_path=tool
        )
    )
    res_cfa = api.lineage.mt(
        api.LineageMtParams(
            input=cfa_rcrs, outdir=tmp_path / "mt_cfa", haplogrep_path=tool
        )
    )
    assert res_cfa.metrics["haplogroup"] == res_vcf.metrics["haplogroup"]
    # Each run calls the default tree on the same records.
    vcf_call, cfa_call = haplogrep_calls(tmp_path)
    # Every variant position, REF, and ALT sent to Haplogrep matches identically.
    # (fake_haplogrep records [CHROM, POS, REF, ALT, GT]).
    assert [(r[0], r[1], r[2], r[3]) for r in cfa_call["records"]] == [
        (r[0], r[1], r[2], r[3]) for r in vcf_call["records"]
    ]

    # CHM13v2.0 chrM cFASTA (detected purely from sequence + M5, no --ref)
    # CHM13 pos 174 corresponds to rCRS 750; CHM13 pos 9631 already carries C (= rCRS 10208C).
    chm13_chars = list(chm13)
    chm13_chars[174 - 1] = "G"
    cfa_chm13 = _write_indexed_cfa(
        tmp_path / "sample_chm13.cfa.gz",
        {"chrM": "".join(chm13_chars)},
        sample="CHM13_MT",
        md5s={"chrM": CHM13_CHRM_MD5},
    )
    res_chm13 = api.lineage.mt(
        api.LineageMtParams(
            input=cfa_chm13, outdir=tmp_path / "mt_chm13", haplogrep_path=tool
        )
    )
    assert "mapped onto the rCRS" in str(res_chm13.details.get("mt_reference", ""))
    chm13_call = haplogrep_calls(tmp_path)[-1]
    chm13_positions = {int(r[1]) for r in chm13_call["records"]}
    assert {750, 10208} <= chm13_positions

    # Reject Yoruba 16571 bp chrM and --contamination on cFASTA
    yoruba = _write_indexed_cfa(
        tmp_path / "yoruba.cfa.gz", {"chrM": "A" * 16571}, sample="YOR"
    )
    with pytest.raises(api.CommandFailed, match="Yoruba|16571|rCRS"):
        api.lineage.mt(
            api.LineageMtParams(
                input=yoruba, outdir=tmp_path / "mt_yor", haplogrep_path=tool
            )
        )
    with pytest.raises(api.CommandFailed, match="contamination|allele fractions"):
        api.lineage.mt(
            api.LineageMtParams(
                input=cfa_rcrs,
                contamination=True,
                outdir=tmp_path / "mt_contam",
                haplogrep_path=tool,
            )
        )


def test_lineage_y_cfasta_matches_vcf_and_respects_sex_gate(tmp_path: Path):
    """lineage y classifies .cfa.gz directly without --ref and matches VCF exactly."""
    tree_path = tmp_path / "mini_tree.json"
    tree_path.write_text(
        json.dumps(
            {
                'ROOT (Y-Chromosome "Adam")': ["A"],
                "A": ["R1"],
                "R1": ["R1b", "R1a"],
                "R1b": [],
                "R1a": [],
            }
        ),
        encoding="utf-8",
    )
    pos_path = tmp_path / "mini_pos.tsv"
    markers = [
        ("chrY", "M_A", "A", 100, "A->G", "A", "G"),
        ("chrY", "M_R1", "R1", 200, "C->T", "C", "T"),
        ("chrY", "M_R1b", "R1b", 300, "G->A", "G", "A"),
        ("chrY", "M_R1a", "R1a", 400, "T->C", "T", "C"),
        ("chrY", "M_UNCALLED", "R1b", 500, "A->C", "A", "C"),
    ]
    pos_path.write_text(
        "".join("\t".join(map(str, row)) + "\n" for row in markers),
        encoding="utf-8",
    )

    ref_y = ["A"] * 1000
    for _, _, _, pos, _, anc, _ in markers:
        ref_y[pos - 1] = anc
    ref_fa = tmp_path / "ref.fa"
    write_fasta(ref_fa, {"chrX": "A" * 2000, "chrY": "".join(ref_y)})

    # Sample carries derived A, R1, R1b; ancestral R1a; uncalled at 500.
    sample_y = list(ref_y)
    sample_y[100 - 1] = "G"
    sample_y[200 - 1] = "T"
    sample_y[300 - 1] = "A"
    sample_y[500 - 1] = "N"

    cfa_male = _write_indexed_cfa(
        tmp_path / "male_y.cfa.gz",
        {"chrX": "A" * 2000, "chrY": "".join(sample_y)},
        sample="MALE_Y",
        reference="GRCh38",
    )

    vcf_path = tmp_path / "male_y.vcf"
    vcf_rows = [
        "##fileformat=VCFv4.2",
        "##contig=<ID=chrX,length=2000>",
        "##contig=<ID=chrY,length=1000>",
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tMALE_Y",
        "chrY\t100\t.\tA\tG\t60\tPASS\t.\tGT:DP\t1:25",
        "chrY\t200\t.\tC\tT\t60\tPASS\t.\tGT:DP\t1:25",
        "chrY\t300\t.\tG\tA\t60\tPASS\t.\tGT:DP\t1:25",
        "chrY\t400\t.\tT\t.\t60\tPASS\t.\tGT:DP\t0:25",
    ]
    vcf_path.write_text("\n".join(vcf_rows) + "\n", encoding="utf-8")
    vcf_gz = bgzip_index(vcf_path)

    res_vcf = api.lineage.y(
        api.LineageYParams(
            input=vcf_gz,
            ref=ref_fa,
            build="hg38",
            tree_file=tree_path,
            pos_file=pos_path,
            no_ref_inference=True,
            outdir=tmp_path / "y_vcf",
        )
    )
    # No --ref passed for cFASTA!
    res_cfa = api.lineage.y(
        api.LineageYParams(
            input=cfa_male,
            build="hg38",
            tree_file=tree_path,
            pos_file=pos_path,
            outdir=tmp_path / "y_cfa",
        )
    )
    assert res_cfa.metrics["haplogroup"] == "R1b"
    assert res_cfa.metrics["haplogroup"] == res_vcf.metrics["haplogroup"]
    assert res_cfa.metrics["qc_score"] == res_vcf.metrics["qc_score"]

    # Female .cfa is blocked unless --force is set.
    female_cfa = tmp_path / "female_y.cfa"
    female_cfa.write_text(
        f">chrX [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=FEM]\n"
        + ("A" * 1950 + "R" * 50)
        + "\n>chrY\n"
        + ("N" * 1000)
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(api.CommandFailed, match="No Y chromosome detected"):
        api.lineage.y(
            api.LineageYParams(
                input=female_cfa,
                build="hg38",
                tree_file=tree_path,
                pos_file=pos_path,
                outdir=tmp_path / "y_female",
            )
        )


@pytest.mark.parametrize("indexed", [True, False])
def test_y_private_checks_cfasta_y_reference_m5(tmp_path: Path, indexed: bool):
    import hashlib

    from wgsextract_cli.commands._lineage.cfasta_yprivate import select_cfasta_y_calls
    from wgsextract_cli.core.utils import WGSExtractError

    cfa = _write_indexed_cfa(
        tmp_path / "sample.cfa",
        {"chrY": "ACGT"},
        md5s={"chrY": hashlib.md5(b"ACGT").hexdigest()},
        compress=False,
    )
    if not indexed:
        Path(f"{cfa}.fai").unlink()
    ref = write_fasta(tmp_path / "other.fa", {"Y": "ACTT"})
    out = tmp_path / "calls.vcf"
    with pytest.raises(WGSExtractError, match="M5"):
        select_cfasta_y_calls(str(cfa), str(ref), "chrY", [(0, 4)], out)
    assert not out.exists()


@pytest.mark.parametrize("indexed_reference", [True, False])
def test_lineage_y_private_cfasta_finds_novel_snvs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indexed_reference: bool
):
    """lineage y-private scans Poz intervals on .cfa.gz and filters known markers."""
    import copy
    import hashlib

    from wgsextract_cli.commands._lineage import yprivate
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.ydna.yleaf_native import trees

    ref_seq = "ACGT" * 500  # 2,000 bp synthetic chrY
    ref_fa = tmp_path / "y_ref.fa"
    write_fasta(ref_fa, {"chrY": ref_seq})
    if not indexed_reference:
        Path(f"{ref_fa}.fai").unlink()

    # Place: pos 100 known SNV (T->C), pos 200 novel SNV (T->G), pos 300 het R (skipped), pos 400 unread N.
    cons = list(ref_seq)
    cons[100 - 1] = "C"  # ref[99] == 'T'
    cons[200 - 1] = "G"  # ref[199] == 'T'
    cons[300 - 1] = "R"
    cons[400 - 1] = "N"
    cfa = _write_indexed_cfa(
        tmp_path / "male_priv.cfa.gz",
        {"chrY": "".join(cons)},
        sample="PRIV1",
    )

    library = tmp_path / "library"
    monkeypatch.setitem(settings, "reference_library", str(library))
    yfull_rows = b"chrY\tKNOWN1\tR1b\t100\tT->C\tT\tC\n"
    meta = copy.deepcopy(trees.MANIFEST["trees"]["yfull"])
    meta["modules"]["positions"]["files"] = {
        "t2t/new_positions.txt": {
            "size": len(yfull_rows),
            "sha256": hashlib.sha256(yfull_rows).hexdigest(),
        }
    }
    monkeypatch.setitem(trees.MANIFEST["trees"], "yfull", meta)
    pos_file = (
        trees.module_root("yfull", "positions", library) / "t2t/new_positions.txt"
    )
    pos_file.parent.mkdir(parents=True, exist_ok=True)
    pos_file.write_bytes(yfull_rows)

    monkeypatch.setattr(yprivate, "y_build", lambda contigs, chr_y: "t2t")
    monkeypatch.setattr(yprivate, "poz_intervals", lambda build: [(50, 500)])

    res = api.lineage.y_private(
        api.YPrivateParams(
            input=cfa,
            ref=ref_fa,
            build="t2t",
            outdir=tmp_path / "ypriv_out",
            force=True,
        )
    )
    assert res.metrics["y_called_snvs"] == 2
    assert res.metrics["y_known_snvs"] == 1
    assert res.metrics["y_private_candidates"] == 1
    assert any(w.code == "y_private_cfasta_no_depth" for w in res.warnings)
    candidates = res.details["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["pos"] == 200
    assert candidates[0]["ref"] == "T"
    assert candidates[0]["alt"] == "G"
    assert candidates[0]["alt_reads"] is None
    assert (tmp_path / "ypriv_out/y_private/male_priv.y_private.vcf.gz.tbi").is_file()


def test_ancestry_admixture_cfasta_exact_parity_with_vcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """ancestry admixture on .cfa.gz (no --ref) matches VCF proportions and PCs exactly."""
    truth = [0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0]
    fixture = build_ancestry_fixture(tmp_path / "anc_ref", truth, sites_per_contig=1100)
    monkeypatch.setattr(ancestry_reference, "SHA256", fixture["sha256"])

    vcf_path = ancestry_calls_vcf(
        fixture, tmp_path / "sample.vcf.gz", variants_only=False
    )

    # Convert the VCF directly to .cfa.gz using `consensus cfasta` (end-to-end pipeline!).
    to_fasta_res = api.consensus.cfasta(
        api.ConsensusCfastaParams(
            input=vcf_path,
            ref=fixture["fasta"],
            min_dp=0,
            min_gq=0,
            outdir=tmp_path / "cfa_out",
        )
    )
    cfa = Path(to_fasta_res.outputs[0].path)

    res_vcf = api.ancestry.admixture(
        api.AncestryAdmixtureParams(
            input=vcf_path,
            ref=fixture["fasta"],
            build="hg38",
            bootstrap=0,
            outdir=tmp_path / "anc_vcf",
        )
    )
    res_cfa = api.ancestry.admixture(
        api.AncestryAdmixtureParams(
            input=cfa,
            ref=fixture["fasta"].parent,  # reference library dir only (no FASTA needed)
            build="hg38",
            bootstrap=0,
            outdir=tmp_path / "anc_cfa",
        )
    )
    assert res_cfa.metrics["ancestry_sites"] == res_vcf.metrics["ancestry_sites"]
    for key, val in res_vcf.metrics.items():
        if key.startswith(("ancestry_k7_", "ancestry_k12_", "ancestry_pc")):
            assert res_cfa.metrics[key] == val, (key, res_cfa.metrics[key], val)


def test_ancestry_relate_cfasta_somalier_vcf_preparation(tmp_path: Path):
    """prepare_cfasta_somalier_vcf produces exact GT:AD calls for male & female .cfa."""
    sites_vcf = tmp_path / "sites.vcf"
    sites_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n'
        "##contig=<ID=chr1,length=1000>\n"
        "##contig=<ID=chrX,length=1000>\n"
        "##contig=<ID=chrY,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\tAF=0.5\n"
        "chr1\t20\t.\tC\tT\t.\tPASS\tAF=0.5\n"
        "chr1\t30\t.\tG\tA\t.\tPASS\tAF=0.5\n"
        "chr1\t40\t.\tT\tC\t.\tPASS\tAF=0.5\n"
        "chrX\t50\t.\tA\tG\t.\tPASS\tAF=0.5\n"
        "chrY\t60\t.\tC\tT\t.\tPASS\tAF=0.5\n",
        encoding="utf-8",
    )
    sites_gz = bgzip_index(sites_vcf)

    chr1 = list("A" * 1000)
    chr1[10 - 1] = "A"  # 0/0
    chr1[20 - 1] = "Y"  # C/T -> 0/1
    chr1[30 - 1] = "A"  # 1/1
    chr1[40 - 1] = "N"  # uncalled -> skipped
    chrx = list("A" * 1000)
    chrx[50 - 1] = "R"  # A/G het (female)
    chry = list("N" * 1000)  # all N (female)

    cfa = _write_indexed_cfa(
        tmp_path / "mom.cfa.gz",
        {"chr1": "".join(chr1), "chrX": "".join(chrx), "chrY": "".join(chry)},
        sample="MOM",
    )
    items = relate_cmd._read_inputs([str(cfa)])
    assert len(items) == 1
    assert items[0].kind == "cfasta"
    assert items[0].names == ["MOM"]
    assert "##contig=<ID=chr1,length=1000>" in items[0].header

    out_dir = tmp_path / "extract"
    out_dir.mkdir()
    vcf_gz, coverage = prepare_cfasta_somalier_vcf(cfa, str(sites_gz), out_dir, "MOM")
    assert Path(f"{vcf_gz}.tbi").is_file()
    assert len(coverage) == 1 and not coverage[0].variants_only

    with gzip.open(vcf_gz, "rt", encoding="utf-8") as fh:
        records = [
            line.rstrip("\n").split("\t") for line in fh if not line.startswith("#")
        ]
    by_pos = {(r[0], int(r[1])): r[9] for r in records}
    assert by_pos == {
        ("chr1", 10): "0/0:20,0",
        ("chr1", 20): "0/1:10,10",
        ("chr1", 30): "1/1:0,20",
        ("chrX", 50): "0/1:10,10",
    }
    assert ("chr1", 40) not in by_pos
    assert ("chrY", 60) not in by_pos


def test_ancestry_roh_cfasta_exact_parity_with_vcf(tmp_path: Path):
    """ancestry roh on .cfa.gz matches VCF segments, F_ROH, and GNAS flag identically."""
    rng = random.Random(2324)
    chr20_len = load_annotations("hg38").contigs["chr20"]
    step = 20_000
    # 50-62 Mb overlaps GNAS (58.84-58.91 Mb) -> flagged for possible isodisomy.
    gnas_run = (50_000_000, 62_000_000)

    af_lines = []
    vcf_lines = [
        "##fileformat=VCFv4.2",
        f"##contig=<ID=chr20,length={chr20_len}>",
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tROH1",
    ]
    # Sparse chr20 consensus: store N everywhere except marker positions (compresses tiny in BGZF!).
    seq = bytearray(b"N" * chr20_len)
    for pos in range(100_000, 64_000_000, step):
        af = 0.2 + 0.4 * ((pos // step) % 3) / 2
        af_lines.append(f"chr20\t{pos}\tA,G\t{af:.2f}\n")
        if gnas_run[0] <= pos <= gnas_run[1]:
            gt = "1/1" if rng.random() < af else "0/0"
            code = b"G" if gt == "1/1" else b"A"
        else:
            u = rng.random()
            if u < af * af:
                gt, code = "1/1", b"G"
            elif u < af * af + 2 * af * (1 - af):
                gt, code = "0/1", b"R"
            else:
                gt, code = "0/0", b"A"
        vcf_lines.append(f"chr20\t{pos}\t.\tA\tG\t.\tPASS\t.\tGT\t{gt}")
        seq[pos - 1] = code[0]

    af_table = tmp_path / "af.tsv"
    af_table.write_text("".join(af_lines), encoding="utf-8")

    vcf = tmp_path / "roh.vcf"
    vcf.write_text("\n".join(vcf_lines) + "\n", encoding="utf-8")
    vcf_gz = bgzip_index(vcf)

    cfa = _write_indexed_cfa(
        tmp_path / "roh.cfa.gz",
        {"chr20": seq},
        sample="ROH1",
        reference="GRCh38",
    )

    res_vcf = api.ancestry.roh(
        api.AncestryRohParams(
            input=vcf_gz,
            af_file=af_table,
            af_build="hg38",
            min_gq=0,
            outdir=tmp_path / "roh_vcf",
        )
    )
    res_cfa = api.ancestry.roh(
        api.AncestryRohParams(
            input=cfa,
            af_file=af_table,
            af_build="hg38",
            outdir=tmp_path / "roh_cfa",
        )
    )

    assert res_cfa.metrics["roh_segments"] == res_vcf.metrics["roh_segments"]
    assert res_cfa.metrics["roh_total_bp"] == res_vcf.metrics["roh_total_bp"]
    assert res_cfa.metrics["roh_froh"] == res_vcf.metrics["roh_froh"]
    assert res_cfa.metrics["roh_markers"] == res_vcf.metrics["roh_markers"]
    assert res_cfa.metrics["roh_flags"] == res_vcf.metrics["roh_flags"] >= 1

    # Validate output JSON document against official schema.
    schema = json.loads(ROH_SCHEMA.read_text(encoding="utf-8"))
    report_json = json.loads(
        (tmp_path / "roh_cfa/roh.roh.json").read_text(encoding="utf-8")
    )
    jsonschema.Draft202012Validator(schema).validate(report_json)
    assert report_json["markers"]["reference_calls"] is True
    assert any("consensus FASTA" in n for n in report_json["notes"])

    # Verify TSV segments match row-for-row.
    with (
        (tmp_path / "roh_vcf/roh.roh.tsv").open(encoding="utf-8") as f1,
        (tmp_path / "roh_cfa/roh.roh.tsv").open(encoding="utf-8") as f2,
    ):
        assert list(csv.DictReader(f1, delimiter="\t")) == list(
            csv.DictReader(f2, delimiter="\t")
        )


@pytest.mark.usefixtures("mini_tree")
def test_stage5_review_regressions(tmp_path: Path) -> None:
    """Regressions for quick_sex noise/chrX-only/scope, mt zero warnings, and Y accession."""
    from wgsextract_cli.commands._lineage.cfasta_yprivate import select_cfasta_y_calls
    from wgsextract_cli.core import read_scope

    # 1a. chrX-only unindexed .cfa must return Unknown (not Female).
    x_only = tmp_path / "x_only.cfa"
    x_only.write_text(
        f">chrX [LN=200] [format={CONSENSUS_FASTA_FORMAT_VERSION}]\n"
        + ("R" * 200)
        + "\n",
        encoding="utf-8",
    )
    assert detect_sex(x_only).value == "Unknown"

    # 1b. Real GRCh38 female with 100 bp chrY noise (>=50 bp, <1%) still detects Female.
    x_len, y_len = 156_040_895, 57_227_415
    x_seq = (
        b"A" * 3_000_000 + (b"R" + b"A" * 999) * 147_000 + b"A" * (x_len - 150_000_000)
    )
    # 100 called bp inside nonpar chrY window (~18.5 Mb region) -> <0.01 fraction
    y_seq = b"N" * 20_000_000 + b"A" * 100 + b"N" * (y_len - 20_000_100)
    grch38_female = _write_indexed_cfa(
        tmp_path / "female38.cfa.gz",
        {"chrX": x_seq, "chrY": y_seq},
        sample="F38",
        reference="GRCh38",
    )
    assert detect_sex(grch38_female).value == "Female"

    # 1c. read_scope blocks .fai sidecar access cleanly.
    with read_scope.limited_to(lambda p: not str(p).endswith(".fai")):
        ev = detect_sex(grch38_female)
        assert ev.value == "Unknown"
        assert "unavailable" in ev.method

    # 2. Multi-contig lineage mt emits 0 contigs_skipped warnings.
    rcrs_seq, _ = pinned_sequences()
    mt_chars = list(rcrs_seq)
    mt_chars[72] = "G"
    mt_chars[262] = "R"  # heteroplasmy
    cfa_multi = _write_indexed_cfa(
        tmp_path / "multi_mt.cfa.gz",
        {"chr1": "ACGT" * 25, "chr2": "ACGT" * 25, "chrM": "".join(mt_chars)},
        sample="MTWARN",
        reference="GRCh38",
        md5s={"chrM": RCRS_MD5},
    )
    tool = fake_haplogrep(tmp_path)
    mt_res = api.lineage.mt(
        api.LineageMtParams(
            input=cfa_multi,
            outdir=tmp_path / "mt_multi_out",
            haplogrep_path=tool,
        )
    )
    assert mt_res.exit_code == 0
    assert not any(w.get("code") == "contigs_skipped" for w in mt_res.warnings)

    # 3. lineage y-private supports RefSeq primary Y accession vs chrY ref.
    y_cfa = _write_indexed_cfa(
        tmp_path / "acc_y.cfa.gz",
        {"NC_000024.10": "ACGTACGTAC"},
        sample="YACC",
    )
    y_ref = write_fasta(tmp_path / "ref_y.fa", {"chrY": "ACGTAGGTAC"})
    y_out = tmp_path / "y_acc.vcf"
    select_cfasta_y_calls(str(y_cfa), str(y_ref), "NC_000024.10", [(0, 10)], y_out)
    lines = [
        ln
        for ln in y_out.read_text(encoding="utf-8").splitlines()
        if not ln.startswith("#")
    ]
    assert len(lines) == 1
    assert lines[0].startswith("NC_000024.10\t6\t.\tG\tC\t")


def test_rcrs_checksum_survives_ordinary_gzip_reference(tmp_path: Path):
    from wgsextract_cli.commands._lineage.cfasta_mt import cfasta_mt_vcf
    from wgsextract_cli.core.results import CommandResult, collecting

    rcrs, _ = pinned_sequences()
    source = _write_indexed_cfa(
        tmp_path / "sample.cfa.gz",
        {"chrM": rcrs},
        sample="MT_SAMPLE",
        md5s={"chrM": RCRS_MD5},
    )
    ref = tmp_path / "genome.fa.gz"
    ref.write_bytes(gzip.compress(f">chrM\n{rcrs}\n".encode()))
    with collecting(result := CommandResult(command="lineage mt")):
        mt = cfasta_mt_vcf(str(source), ref, tmp_path, str(tmp_path / "mt.vcf.gz"))
    assert Path(mt.variants).is_file()
    assert any(
        w.code == "probe_failed" and str(ref) in w.message for w in result.warnings
    )


def test_ancestry_recognizes_binary_cfasta():
    from wgsextract_cli.commands.ancestry._cfasta import is_cfasta

    assert is_cfasta(Path("sample.bfa"))
