"""Tests for ``wgsextract consensus cfasta`` and ``consensus to-gvcf`` (.cfa format)."""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index as bgzip_index,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
)
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.raw.consensus_codes import (
    decode_consensus_base,
    encode_consensus_pair,
    encode_insertion_pair,
    parse_fasta_header,
)
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.vcf_input import is_gvcf

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_FAIDX_LOCK = threading.Lock()

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _install_fast_samtools_faidx(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    """Serve exact 3-arg ``samtools faidx <fasta>`` indexing calls via pysam."""
    if _pysam is None:
        return None
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return None
    try:
        samtools_expected = Path(configured).resolve()
    except OSError:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if len(cmd) == 3 and isinstance(cmd[0], str):
            exe = cmd[0]
            sub, target_arg = cmd[1], cmd[2]
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            compatible_stdin = stdin in (None, subprocess.DEVNULL)
            if (
                same_cwd
                and compatible_stdin
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
                and sub == "faidx"
                and isinstance(target_arg, (str, os.PathLike))
            ):
                path_env = env["PATH"]
                target = str(target_arg)
                if target and not target.startswith("-"):
                    try:
                        candidate = (
                            shutil.which(exe, path=path_env)
                            if os.sep not in exe and "/" not in exe
                            else exe
                        )
                        matches = bool(
                            candidate and Path(candidate).resolve() == samtools_expected
                        )
                    except OSError:
                        matches = False
                    if matches:
                        ok = False
                        try:
                            with _PYSAM_FAIDX_LOCK:
                                _pysam.faidx(target)
                            ok = True
                        except Exception:
                            ok = False
                        if ok:
                            cmd_list = [str(part) for part in cmd]
                            text = bool(kwargs.get("text") or kwargs.get("encoding"))
                            stdout_target = kwargs.get("stdout")
                            stderr_target = kwargs.get("stderr")
                            if stderr_target == subprocess.STDOUT:
                                stderr_target = None
                            out_stream, out_data = _deliver_stream(
                                stdout_target,
                                "",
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
    return _spawn


@pytest.fixture(autouse=True)
def _fast_cfasta_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    hook = _install_fast_samtools_faidx(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


def _run_cli(*args: str) -> None:
    code, stdout, stderr = run_cli_in_process(list(args))
    assert code == 0, f"wgsextract {' '.join(args)} failed ({code}): {stdout}{stderr}"


def _write_ref(path: Path, contigs: dict[str, str]) -> Path:
    path.write_bytes(
        "".join(f">{name}\n{seq}\n" for name, seq in contigs.items()).encode("ascii")
    )
    if _pysam is not None:
        with _PYSAM_FAIDX_LOCK:
            _pysam.faidx(str(path))
    else:
        run_command(["samtools", "faidx", str(path)], capture_output=True)
    return path


def _write_gvcf(
    path: Path,
    body: str,
    contigs: dict[str, int],
    *,
    samples: tuple[str, ...] = ("NA12878",),
    extra_header: str = "",
) -> Path:
    header = (
        "##fileformat=VCFv4.2\n"
        "##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n"
        + extra_header
        + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in contigs.items())
        + '##FILTER=<ID=FAIL,Description="Failed QC">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="SV type">\n'
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##ALT=<ID=DEL,Description="Deletion">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min block depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
        + ("".join(f"\t{s}" for s in ("FORMAT", *samples)) if samples else "")
        + "\n"
    )
    return Path(fast_bgzip_index_text(path, header + body))


def _read_cfa(path: Path) -> tuple[list[tuple[str, dict[str, str]]], dict[str, str]]:
    """Read a .cfa or .cfa.gz file into ordered headers and {name: seq}."""
    opener = gzip.open if path.name.endswith(".gz") else open
    headers: list[tuple[str, dict[str, str]]] = []
    seqs: dict[str, str] = {}
    name = ""
    chunks: list[str] = []
    with opener(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith(">"):
                if name:
                    seqs[name] = "".join(chunks)
                parsed = parse_fasta_header(line)
                name = parsed.name
                headers.append((parsed.name, parsed.modifiers))
                chunks = []
            else:
                chunks.append(line.strip())
        if name:
            seqs[name] = "".join(chunks)
    return headers, seqs


def _rec(
    pos: int,
    ref: str,
    alt: str,
    gt: str,
    *,
    chrom: str = "chr1",
    flt: str = "PASS",
    info: str = ".",
    fmt: str = "GT:DP:GQ",
    sample_val: str | None = None,
) -> str:
    val = sample_val if sample_val is not None else f"{gt}:30:40"
    return f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\t{flt}\t{info}\t{fmt}\t{val}\n"


def _blk(
    pos: int, base: str, end: int, *, dp: int = 30, gt: str = "0/0", chrom: str = "chr1"
) -> str:
    return _rec(
        pos,
        base,
        "<NON_REF>",
        gt,
        chrom=chrom,
        info=f"END={end}",
        fmt="GT:MIN_DP:GQ",
        sample_val=f"{gt}:{dp}:40",
    )


@pytest.mark.parametrize(
    ("a1", "a2", "expected"),
    [
        ("A", "A", "A"),
        ("C", "C", "C"),
        ("G", "G", "G"),
        ("T", "T", "T"),
        ("A", "G", "R"),
        ("C", "T", "Y"),
        ("C", "G", "S"),
        ("A", "T", "W"),
        ("G", "T", "K"),
        ("A", "C", "M"),
        ("-", "A", "B"),
        ("-", "C", "D"),
        ("-", "G", "H"),
        ("-", "T", "V"),
        ("-", "-", "-"),
        (".", ".", "N"),
        ("A", ".", "N"),
        ("N", "A", "N"),
    ],
)
def test_diploid_code_scientific_contract(a1: str, a2: str, expected: str) -> None:
    """Every IUPAC diploid & BDHV het-deletion code encodes and decodes symmetrically."""
    assert encode_consensus_pair(a1, a2) == expected
    assert encode_consensus_pair(a2, a1) == expected
    if expected != "N":
        d1, d2 = decode_consensus_base(expected)
        assert encode_consensus_pair(d1, d2) == expected


def test_gvcf_to_cfa_encodes_all_variant_classes_and_headers(tmp_path: Path) -> None:
    """Verify SNVs, het/hom deletions, spanning '*', insertions, ref-N, and headers."""
    # Positions 1..30:
    # 1-5: ACGTA, 6-10: CGTAC, 11-15: NNNAC, 16-20: GTACG, 21-25: TACGT, 26-30: ACGTA
    ref_seq = "ACGTACGTACNNNACGTACGTACGTACGTA"
    ref = _write_ref(tmp_path / "hs38_mini.fa", {"chr1": ref_seq})

    body = "".join(
        [
            _rec(1, "A", "<X>", "0/0", info="END=2"),  # #1899: legacy block ALT
            _rec(3, "G", "A,<NON_REF>", "0/1"),  # het SNV G/A -> R
            _rec(4, "T", "C,<NON_REF>", "1/1"),  # hom alt T->C
            _rec(5, "A", "C,G,<NON_REF>", "1/2"),  # multiallelic C/G -> S
            _rec(6, "CG", "C,<NON_REF>", "0/1"),  # het del G at 7 -> C, H (-G)
            _rec(8, "TA", "T,<NON_REF>", "1/1"),  # hom del A at 9 -> T, -
            _rec(10, "C", "CTT,<NON_REF>", "0/1"),  # het ins after 10 -> c + chr1_10=VV
            # pos 11 is ref N and absent -> must remain uppercase 'N'
            _rec(12, "N", "A,<NON_REF>", "1/1"),  # called base over ref N -> A
            _rec(13, "N", "<NON_REF>", "./."),  # missing over ref N -> N
            _rec(14, "A", "AGG,<NON_REF>", "1/1"),  # hom ins after 14 -> a + chr1_14=GG
            _blk(15, "C", 17, dp=25),
            _rec(18, "A", "<NON_REF>", "./."),  # missing non-N -> '.'
            # pos 19-20 absent non-N -> '..'
            _rec(21, "TA", "T,TAA,<NON_REF>", "1/2"),  # compound het del+ins
            _rec(23, "CG", "TA,<NON_REF>", "0/1"),  # het MNV -> Y, R
            _rec(25, "T", "TGG,TC,<NON_REF>", "1/2"),  # compound unequal ins
            _blk(26, "A", 30),
        ]
    )
    gvcf = _write_gvcf(tmp_path / "sample.g.vcf.gz", body, {"chr1": len(ref_seq)})
    outdir = tmp_path / "out"

    _run_cli(
        "consensus",
        "cfasta",
        "--input",
        str(gvcf),
        "--ref",
        str(ref),
        "--outdir",
        str(outdir),
    )

    cfa = outdir / "sample.cfa.gz"
    assert cfa.is_file()
    assert Path(f"{cfa}.fai").is_file()
    assert Path(f"{cfa}.gzi").is_file()

    headers, seqs = _read_cfa(cfa)
    # Reference contig comes first; insertion contigs follow in ascending anchor order.
    assert [name for name, _ in headers] == [
        "chr1",
        "chr1_10",
        "chr1_14",
        "chr1_22",
        "chr1_25",
    ]

    chr1_mods = headers[0][1]
    assert chr1_mods["LN"] == "30"
    assert chr1_mods["M5"] == hashlib.md5(ref_seq.encode("ascii")).hexdigest()
    assert chr1_mods["name"] == "NA12878"
    assert chr1_mods["reference"] == "hs38_mini"
    assert chr1_mods["assembly_type"] == "diploid"
    assert chr1_mods["organism"] == "Homo sapiens"

    # Main sequence preserves exact 30 bp reference coordinate length.
    assert len(seqs["chr1"]) == 30
    expected_main = (
        "AC"  # 1-2: ref block AC
        "RCS"  # 3-5: R (G/A), C (T->C), S (C/G)
        "CH"  # 6-7: het del G -> C, H (-G)
        "T-"  # 8-9: hom del A -> T, -
        "c"  # 10: het ins CTT -> lowercase c
        "NAN"  # 11-13: ref-N absent (N), ref-N called (A), ref-N missing (N)
        "a"  # 14: hom ins AGG -> lowercase a
        "CGT"  # 15-17: ref block CGT
        "NNN"  # 18-20: missing (N) + absent (NN)
        "Tb"  # 21-22: compound het TA->T,TAA -> T, b (-A + ins B after 22)
        "YR"  # 23-24: het MNV CG->TA
        "t"  # 25: compound ins TGG,TC -> lowercase t
        "ACGTA"  # 26-30: ref block ACGTA
    )
    assert seqs["chr1"] == expected_main
    assert seqs["chr1_10"] == "VV"  # -T, -T
    assert seqs["chr1_14"] == "GG"  # G/G, G/G
    assert seqs["chr1_22"] == "B"  # -A
    assert seqs["chr1_25"] == "SH"  # (G/C=S, G/-=H)

    # samtools faidx must randomly access both main and insertion contigs.
    fetched = run_command(
        ["samtools", "faidx", str(cfa), "chr1_25"], capture_output=True
    ).stdout
    assert fetched.splitlines()[-1] == "SH"


def test_spanning_deletion_star_and_symbolic_del(tmp_path: Path) -> None:
    """Spanning '*' SNV on opposite haplotype becomes BDHV; unread and ref-N use 'N'."""
    ref_seq = "ACGTANNCGT"
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": ref_seq})
    body = "".join(
        [
            _rec(1, "A", "<NON_REF>", "0/0", info="END=2"),
            _rec(3, "GT", "G,<NON_REF>", "0/1"),  # het del T at pos 4
            _rec(4, "T", "*,C,<NON_REF>", "1/2"),  # spanning del + C at pos 4 -> D (-C)
            _rec(5, "A", "<NON_REF>", "0/."),  # partial missing -> 'N'
            _rec(
                6, "N", "G,<NON_REF>", "1/1"
            ),  # called over ref N -> 'G' (never lowercase 'n')
            # pos 7 is ref N absent -> 'N'
            _rec(
                8, "C", "<DEL>", "0/1", info="SVTYPE=DEL;END=10"
            ),  # het SV del 9-10 -> C, H, V
        ]
    )
    gvcf = _write_gvcf(tmp_path / "span.g.vcf.gz", body, {"chr1": len(ref_seq)})
    outdir = tmp_path / "out"

    _run_cli(
        "consensus",
        "cfasta",
        "--input",
        str(gvcf),
        "--ref",
        str(ref),
        "--outdir",
        str(outdir),
        "--no-compress",
    )

    cfa = outdir / "span.cfa"
    assert cfa.is_file()
    assert Path(f"{cfa}.fai").is_file()
    _, seqs = _read_cfa(cfa)
    assert seqs["chr1"] == "ACGDNGNCHV"


def test_bidirectional_roundtrip_gvcf_cfa_gvcf_cfa(tmp_path: Path) -> None:
    """gVCF -> .cfa.gz -> gVCF -> .cfa.gz is lossless across all diploid codes."""
    ref_contigs = {
        "chr1": "ACGTACGTACNNNACGTACGTACGTACGTA" * 3,  # 90 bp
        "chr2": "GCTAGCTAGCTAGCTAGCTAGCTAGCTAGC",  # 30 bp
        "chrM": "TTAACCGGAATTCCGGAATT",  # 20 bp
    }
    ref = _write_ref(tmp_path / "ref.fa", ref_contigs)
    body = "".join(
        [
            # chr1
            _rec(1, "A", "<NON_REF>", "0/0", info="END=2"),
            _rec(3, "G", "A,<NON_REF>", "0/1"),
            _rec(4, "T", "C,<NON_REF>", "1/1"),
            _rec(5, "A", "C,G,<NON_REF>", "1/2"),
            _rec(6, "CG", "C,<NON_REF>", "0/1"),
            _rec(8, "TA", "T,<NON_REF>", "1/1"),
            _rec(10, "C", "CTT,<NON_REF>", "0/1"),
            _rec(12, "N", "A,<NON_REF>", "1/1"),
            _rec(14, "A", "AGG,<NON_REF>", "1/1"),
            _rec(15, "C", "<NON_REF>", "0/0", info="END=17"),
            _rec(21, "TA", "T,TAA,<NON_REF>", "1/2"),
            _rec(23, "CG", "TA,<NON_REF>", "0/1"),
            _rec(25, "T", "TGG,TC,<NON_REF>", "1/2"),
            _rec(26, "A", "<NON_REF>", "0/0", info="END=40"),
            _rec(50, "G", "GAAA,<NON_REF>", "0/1"),
            _rec(51, "T", "<NON_REF>", "0/0", info="END=60"),
            _rec(61, "A", "G,<NON_REF>", "0/1"),
            _rec(62, "C", "<NON_REF>", "0/0", info="END=90"),
            # chr2: multi-base het deletion + leading insertion at pos 1 + delins
            _rec(1, "G", "TTG,<NON_REF>", "1/1", chrom="chr2"),
            _rec(2, "C", "<NON_REF>", "0/0", chrom="chr2", info="END=5"),
            _rec(6, "CTAG", "C,<NON_REF>", "0/1", chrom="chr2"),
            _rec(10, "C", "<NON_REF>", "0/0", chrom="chr2", info="END=14"),
            _rec(15, "TA", "TTTT,<NON_REF>", "1/1", chrom="chr2"),
            _rec(17, "G", "<NON_REF>", "0/0", chrom="chr2", info="END=30"),
            # chrM: haploid calls
            _blk(1, "T", 4, dp=50, gt="0", chrom="chrM"),
            _rec(5, "C", "T,<NON_REF>", "1", chrom="chrM", sample_val="1:50:99"),
            _rec(6, "CG", "C,<NON_REF>", "1", chrom="chrM", sample_val="1:50:99"),
            _rec(8, "G", "GAA,<NON_REF>", "1", chrom="chrM", sample_val="1:50:99"),
            _blk(9, "A", 20, dp=50, gt="0", chrom="chrM"),
        ]
    )
    gvcf1 = _write_gvcf(
        tmp_path / "sample.g.vcf.gz",
        body,
        {k: len(v) for k, v in ref_contigs.items()},
    )
    out1 = tmp_path / "step1"
    out2 = tmp_path / "step2"
    out3 = tmp_path / "step3"

    # Step 1: gVCF -> .cfa.gz via Python API
    res1 = api.consensus.cfasta(
        api.ConsensusCfastaParams(input=gvcf1, ref=ref, outdir=out1)
    )
    cfa1 = out1 / "sample.cfa.gz"
    assert res1.outputs[0].path == str(cfa1)
    assert res1.metrics["contigs_written"] == 3
    assert res1.metrics["insertion_contigs"] == 8

    # Step 2: .cfa.gz -> gVCF via Python API (with haploid chrM)
    res2 = _from(cfa1, ref, out2, haploid_contigs="chrM")
    gvcf2 = out2 / "sample.g.vcf.gz"
    assert res2.outputs[0].path == str(gvcf2) and Path(f"{gvcf2}.tbi").is_file()
    assert is_gvcf(str(gvcf2))
    chrm_gts = _query(gvcf2, "[%GT]\n", "-r", "chrM")
    assert chrm_gts and all("/" not in gt and "|" not in gt for gt in chrm_gts)
    assert _query(gvcf2, "%REF\t%ALT\t[%GT]\n", "-r", "chr1:25-25") == [
        "T\tTC,TGG,<NON_REF>\t1/2"
    ]
    _to(gvcf2, ref, out3)
    h1, s1 = _read_cfa(cfa1)
    h2, s2 = _read_cfa(out3 / "sample.cfa.gz")
    assert [n for n, _ in h1] == [n for n, _ in h2] and s1 == s2


def test_quality_filters_bed_mask_and_region_slice(tmp_path: Path) -> None:
    """--min-dp, --min-gq, FILTER, --mask BED, and --region behave predictably."""
    ref_seq = "ACGTACGTACGTACGTACGT"
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": ref_seq})

    body = "".join(
        [
            _blk(1, "A", 5, dp=20),
            _blk(6, "C", 8, dp=4),  # low MIN_DP
            _rec(9, "A", "G,<NON_REF>", "0/1", sample_val="0/1:25:10"),  # low GQ
            _rec(10, "C", "T,<NON_REF>", "1/1", flt="FAIL"),  # filtered
            _rec(11, "G", "GAA,<NON_REF>", "1/1"),  # masked by BED
            _rec(12, "T", "A,<NON_REF>", "0/1"),  # passing W
            _blk(13, "A", 20, dp=20),
        ]
    )
    gvcf = _write_gvcf(tmp_path / "qc.g.vcf.gz", body, {"chr1": len(ref_seq)})
    mask_bed = tmp_path / "mask.bed"
    mask_bed.write_text("chr1\t10\t11\n", encoding="ascii")  # 0-based [10, 11) = pos 11
    outdir = tmp_path / "out"

    _to(gvcf, ref, outdir, min_dp=10, min_gq=20, mask=mask_bed, region="chr1:5-15")
    cfa = outdir / "qc.cfa.gz"
    headers, seqs = _read_cfa(cfa)
    # Masked insertion at pos 11 was dropped -> no insertion contigs.
    assert [n for n, _ in headers] == ["chr1:5-15"]
    # Pos 5=A, 6-8=NNN(low DP), 9=N(low GQ), 10=N(FAIL), 11=N(BED mask), 12=W, 13-15=ACG
    assert seqs["chr1:5-15"] == "ANNNNNNWACG"

    # Regional round-trip back to gVCF preserves pos 5, 12, 13-15.
    out_gvcf = tmp_path / "out_gvcf"
    _from(cfa, ref, out_gvcf, emit_nocall_blocks=True)
    gvcf_back = out_gvcf / "qc.g.vcf.gz"
    assert _query(gvcf_back, "%POS\t%END\t%REF\t%ALT\t[%GT]\n") == [
        "5\t5\tA\t<NON_REF>\t0/0",
        "6\t11\tC\t<NON_REF>\t./.",
        "12\t12\tT\tA,<NON_REF>\t0/1",
        "13\t15\tA\t<NON_REF>\t0/0",
    ]


def test_from_fasta_rejects_md5_mismatch_length_mismatch_and_microarray_codes(
    tmp_path: Path,
) -> None:
    """Validation refuses wrong reference builds, shifted lengths, and I/E/L codes."""
    ref1 = _write_ref(tmp_path / "ref1.fa", {"chr1": "ACGTACGTAC"})
    ref2 = _write_ref(tmp_path / "ref2.fa", {"chr1": "TTTTTTTTTT"})
    m5 = hashlib.md5(b"ACGTACGTAC").hexdigest()
    for idx, (fname, text, r, match) in enumerate(
        [
            (
                "bad_m5.cfa",
                f">chr1 [LN=10] [M5={m5}]\nACGTACGTAC\n",
                ref2,
                "MD5 mismatch",
            ),
            ("bad_len.cfa", ">chr1\nACGTACGTACG\n", ref1, "Length mismatch"),
            ("micro.cfa", ">chr1\nACGTICGTAC\n", ref1, "Microarray shorthand"),
        ]
    ):
        p = tmp_path / fname
        p.write_text(text, encoding="ascii")
        with pytest.raises(api.CommandFailed, match=match):
            _from(p, r, tmp_path / f"o{idx}")


def test_variant_only_vcf_and_contig_renaming(tmp_path: Path) -> None:
    """Variant-only VCF defaults to --uncalled n; --uncalled ref fills uncalled sites and maps 1/MT to chr1/chrM."""
    ref = _write_ref(
        tmp_path / "ref.fa",
        {"chr1": "ACGTACGTAC", "chrM": "TTAACCGGTT"},
    )
    plain = tmp_path / "vars.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=10>\n"
        "##contig=<ID=MT,length=10>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "1\t3\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\n"
        "MT\t5\t.\tC\tT\t50\tPASS\t.\tGT\t1\n",
        encoding="ascii",
    )
    vcf = Path(bgzip_index(plain, tmp_path / "vars.vcf.gz"))
    outdir = tmp_path / "out"

    api.consensus.cfasta(api.ConsensusCfastaParams(input=vcf, ref=ref, outdir=outdir))
    _, seqs_default = _read_cfa(outdir / "vars.cfa.gz")
    assert seqs_default == {"chr1": "NNRNNNNNNN", "chrM": "NNNNTNNNNN"}

    outdir_ref = tmp_path / "out_ref"
    api.consensus.cfasta(
        api.ConsensusCfastaParams(input=vcf, ref=ref, outdir=outdir_ref, uncalled="ref")
    )
    _, seqs = _read_cfa(outdir_ref / "vars.cfa.gz")
    assert seqs == {"chr1": "ACRTACGTAC", "chrM": "TTAATCGGTT"}


def test_encode_insertion_pair_handles_compound_unequal_lengths() -> None:
    """Helper produces canonical diploid IUPAC/BDHV codes for compound insertions."""
    assert encode_insertion_pair("", "TT") == "VV"
    assert encode_insertion_pair("GG", "GG") == "GG"
    assert encode_insertion_pair("GG", "T") == "KH"
    assert encode_insertion_pair("T", "GG") == "KH"


def _query(vcf: Path, fmt: str, *extra: str) -> list[str]:
    return run_command(
        ["bcftools", "query", *extra, "-f", fmt, str(vcf)], capture_output=True
    ).stdout.splitlines()


def _to(inp: Path, ref: Path, out: Path, **kw: object) -> api.CommandResult:
    return api.consensus.cfasta(
        api.ConsensusCfastaParams(input=inp, ref=ref, outdir=out, **kw)  # type: ignore[arg-type]
    )


def _from(inp: Path, ref: Path, out: Path, **kw: object) -> api.CommandResult:
    return api.consensus.to_gvcf(
        api.ConsensusToGvcfParams(input=inp, ref=ref, outdir=out, **kw)  # type: ignore[arg-type]
    )


def _roundtrip(
    tmp_path: Path, ref: Path, gvcf: Path, tag: str
) -> tuple[dict[str, str], dict[str, str], Path]:
    """Run to-fasta -> from-fasta -> to-fasta and return (seq1, seq2, gvcf2)."""
    stem = gvcf.name.removesuffix(".g.vcf.gz").removesuffix(".vcf.gz")
    _to(gvcf, ref, tmp_path / f"{tag}1")
    cfa1 = tmp_path / f"{tag}1" / f"{stem}.cfa.gz"
    _from(cfa1, ref, tmp_path / f"{tag}2")
    gvcf2 = tmp_path / f"{tag}2" / f"{stem}.g.vcf.gz"
    _to(gvcf2, ref, tmp_path / f"{tag}3")
    cfa2 = tmp_path / f"{tag}3" / f"{stem}.cfa.gz"
    return _read_cfa(cfa1)[1], _read_cfa(cfa2)[1], gvcf2


def test_1850_compound_indel_roundtrip_preserves_reference_slot_genotypes(
    tmp_path: Path,
) -> None:
    """#1850: GACGT with POS=2 REF=ACG ALT=AA,AGA (1/2) must round-trip as GARBT."""
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "GACGT"})
    body = _blk(1, "G", 1) + _rec(2, "ACG", "AA,AGA,<NON_REF>", "1/2") + _blk(5, "T", 5)
    gvcf = _write_gvcf(tmp_path / "compound.g.vcf.gz", body, {"chr1": 5})
    seqs1, seqs2, gvcf2 = _roundtrip(tmp_path, ref, gvcf, "c")
    assert seqs1 == {"chr1": "GARBT"}
    assert "2\tACG\tAA,AGA,<NON_REF>\t1/2" in _query(gvcf2, "%POS\t%REF\t%ALT\t[%GT]\n")
    assert seqs2 == {"chr1": "GARBT"}


def test_1850_from_fasta_rejects_unanchored_deletion_and_truncated_insertion(
    tmp_path: Path,
) -> None:
    """#1850: never fabricate an unread deletion anchor or accept truncated insertion LN."""
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "ACGTACGT"})
    cases = [
        ("unanchored.cfa", ">chr1 [LN=8]\nN-NNNNNN\n", "no adjacent called anchor"),
        ("dot_rejected.cfa", ">chr1 [LN=8]\nACGT.CGT\n", "Unsupported consensus"),
        ("lower_n_rejected.cfa", ">chr1 [LN=8]\nACGTnCGT\n", "Unsupported consensus"),
        (
            "truncated.cfa",
            ">chr1 [LN=8]\nACGTaCGT\n>chr1_5 [LN=2] [anchor=chr1:5]\nG\n",
            "Length mismatch on insertion contig",
        ),
    ]
    for idx, (fname, content, match) in enumerate(cases):
        p = tmp_path / fname
        p.write_text(content, encoding="ascii")
        with pytest.raises(api.CommandFailed, match=match):
            _from(p, ref, tmp_path / f"o{idx}", verify_md5=False)


def test_insertion_anchored_on_reference_n_boundary_overwrites_ns(
    tmp_path: Path,
) -> None:
    """Insertions at a reference N boundary overwrite the N(s) with read bases (never lowercase 'n')."""
    from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader

    # Case 1: 1 N at boundary (pos 3), 3-bp insertion ATG -> overwrites N with 'A' (lowercased 'a'), anchors 'TG' at pos 3.
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "NNNACGT"})
    vcf = _write_gvcf(
        tmp_path / "in.g.vcf.gz",
        "chr1\t3\t.\tN\tNATG,<NON_REF>\t.\tPASS\t.\tGT\t1/1\n"
        "chr1\t4\t.\tA\t<NON_REF>\t.\tPASS\tEND=7\tGT\t0/0\n",
        {"chr1": 7},
    )
    cfa = tmp_path / "out.cfa"
    with cfa.open("w", encoding="utf-8", newline="\n") as out:
        stats = gvcf_to_consensus_fasta(str(vcf), str(ref), out)
    assert stats.insertion_contigs == 1
    assert stats.warnings == []

    with ConsensusFastaReader(cfa) as reader:
        contigs = list(reader.iter_contigs())
    assert len(contigs) == 1
    _hdr, seq, ins_map = contigs[0]
    assert seq == "NNaACGT"
    assert "n" not in seq
    assert 3 in ins_map
    assert ins_map[3].seq == "TG"

    # Case 2: 2-bp insertion AT into a 4-N run -> overwrites 2 N's directly, no insertion contig needed.
    ref_nrun = _write_ref(tmp_path / "ref_nrun.fa", {"chr1": "ACNNNNT"})
    vcf_nrun = _write_gvcf(
        tmp_path / "in_nrun.g.vcf.gz",
        "chr1\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=2\tGT\t0/0\n"
        "chr1\t3\t.\tN\tNAT,<NON_REF>\t.\tPASS\t.\tGT\t1/1\n"
        "chr1\t7\t.\tT\t<NON_REF>\t.\tPASS\tEND=7\tGT\t0/0\n",
        {"chr1": 7},
    )
    cfa_nrun = tmp_path / "out_nrun.cfa"
    with cfa_nrun.open("w", encoding="utf-8", newline="\n") as out_nr:
        stats_nr = gvcf_to_consensus_fasta(str(vcf_nrun), str(ref_nrun), out_nr)
    assert stats_nr.insertion_contigs == 0
    assert stats_nr.warnings == []
    with ConsensusFastaReader(cfa_nrun) as reader:
        _, seq_nr, ins_nr = next(iter(reader.iter_contigs()))
    assert seq_nr == "ACATNNT"
    assert ins_nr == {}

    # Also verify undetermined insertion warnings include chrom:pos.
    vcf2 = _write_gvcf(
        tmp_path / "in2.g.vcf.gz",
        "chr1\t4\t.\tA\tANG,<NON_REF>\t.\tPASS\t.\tGT\t1/1\n",
        {"chr1": 7},
    )
    cfa2 = tmp_path / "out2.cfa"
    with cfa2.open("w", encoding="utf-8", newline="\n") as out2:
        stats2 = gvcf_to_consensus_fasta(str(vcf2), str(ref), out2)
    assert any("chr1:4" in w for w in stats2.warnings)


def test_1850_variant_only_rejected_calls_become_unread_and_ref_mismatch_checked(
    tmp_path: Path,
) -> None:
    """#1850: filtered/low-DP/low-GQ sites mask to '.', and every REF base is verified."""
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "ACGTNACGT"})
    hdr = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=9>\n"
        '##FILTER=<ID=FAIL,Description="fail">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="gt">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="dp">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="gq">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    plain = tmp_path / "vars.vcf"
    plain.write_text(
        hdr
        + "chr1\t2\t.\tC\tT\t50\tFAIL\t.\tGT:DP:GQ\t0/1:30:40\n"
        + "chr1\t3\t.\tG\tA\t50\tPASS\t.\tGT:DP:GQ\t0/1:3:40\n"
        + "chr1\t4\t.\tT\tC\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:5\n"
        + "chr1\t5\t.\tN\tA\t50\tFAIL\t.\tGT:DP:GQ\t1/1:30:40\n"
        + "chr1\t7\t.\tC\tG\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:40\n",
        encoding="ascii",
    )
    vcf = Path(bgzip_index(plain, tmp_path / "vars.vcf.gz"))
    _to(vcf, ref, tmp_path / "o1", min_dp=10, min_gq=20, uncalled="ref")
    # Pos 1,6,8,9 absent -> ref; pos 2,3,4,5 rejected -> 'N'; pos 7 -> 'S'.
    assert _read_cfa(tmp_path / "o1" / "vars.cfa.gz")[1] == {"chr1": "ANNNNASGT"}

    bad_plain = tmp_path / "bad_ref.vcf"
    bad_plain.write_text(
        hdr + "chr1\t1\t.\tATG\tA\t50\tPASS\t.\tGT\t0/1\n", encoding="ascii"
    )
    bad_vcf = Path(bgzip_index(bad_plain, tmp_path / "bad_ref.vcf.gz"))
    with pytest.raises(api.CommandFailed, match="REF allele mismatch at chr1:2"):
        _to(bad_vcf, ref, tmp_path / "o2")


def test_1850_symbolic_del_preserves_other_allele_and_bcf_input_works(
    tmp_path: Path,
) -> None:
    """#1850: <DEL> preserves alternate SNV/insertion allele, and .bcf input succeeds."""
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "ACGACG"})
    body = _rec(1, "A", "<DEL>,G", "1/2", info="SVTYPE=DEL;END=3") + _rec(
        4, "A", "<DEL>,ATT", "1/2", info="SVTYPE=DEL;END=6"
    )
    gvcf = _write_gvcf(tmp_path / "del_other.g.vcf.gz", body, {"chr1": 6})
    bcf = tmp_path / "del_other.bcf"
    run_command(
        ["bcftools", "view", "-Ob", "-o", str(bcf), str(gvcf)], capture_output=True
    )
    assert not Path(f"{bcf}.csi").exists()
    _to(bcf, ref, tmp_path / "out")
    assert not Path(f"{bcf}.csi").exists()  # Input directory stays untouched.
    assert _read_cfa(tmp_path / "out" / "del_other.cfa.gz")[1] == {
        "chr1": "RDHaDH",
        "chr1_4": "VV",
    }


def test_1850_upstream_insertion_and_many_het_snvs_before_deletion_roundtrip(
    tmp_path: Path,
) -> None:
    """#1850: insertions and >10 het SNVs before a deletion stay lossless on from-fasta."""
    ref1 = _write_ref(tmp_path / "ref1.fa", {"chr1": "ACGT"})
    body1 = (
        _blk(1, "A", 1)
        + _rec(2, "C", "CTT,<NON_REF>", "0/1")
        + _rec(3, "GT", "C,<NON_REF>", "1/1")
    )
    s1, s1_rt, _ = _roundtrip(
        tmp_path,
        ref1,
        _write_gvcf(tmp_path / "ins_del.g.vcf.gz", body1, {"chr1": 4}),
        "i",
    )
    assert s1 == {"chr1": "AcC-", "chr1_2": "VV"} and s1_rt == s1

    ref2 = _write_ref(tmp_path / "ref2.fa", {"chr1": "A" * 14 + "C"})
    body2 = "".join(
        [_rec(pos, "A", "G,<NON_REF>", "0/1") for pos in range(1, 13)]
        + [_rec(13, "AA", "A,<NON_REF>", "0/1"), _blk(15, "C", 15)]
    )
    s2, s2_rt, _ = _roundtrip(
        tmp_path,
        ref2,
        _write_gvcf(tmp_path / "many_het.g.vcf.gz", body2, {"chr1": 15}),
        "m",
    )
    assert s2_rt == s2


def test_1850_overlapping_nocall_ref_ambiguity_utf8_and_manifest_index(
    tmp_path: Path,
) -> None:
    """#1850: overlapping ./., ref IUPAC ambiguity R, UTF-8 names, LF, manifest .fai."""
    ref = _write_ref(tmp_path / "hs38_custom.fa", {"chr1": "ACGTRACGT"})
    body = (
        _rec(1, "ACG", "A,<NON_REF>", "1/1")  # hom del pos 2-3
        + _rec(2, "C", "<NON_REF>", "./.")  # overlapping ./. must not clobber deletion
        + _blk(4, "T", 9)
    )
    gvcf = _write_gvcf(
        tmp_path / "sample.g.vcf.gz", body, {"chr1": 9}, samples=("M\u00fcller",)
    )
    res = _to(gvcf, ref, tmp_path / "o1", compress=False)
    cfa = tmp_path / "o1" / "sample.cfa"
    assert res.outputs[0].kind == "fasta"
    assert res.outputs[0].index == str(Path(f"{cfa}.fai"))
    assert b"\r\n" not in cfa.read_bytes()
    headers, seqs = _read_cfa(cfa)
    assert headers[0][1]["name"] == "M\u00fcller" and seqs["chr1"] == "A--TNACGT"

    # Auto-resolve matching reference from a multi-build library + single-base & bad region.
    ref_dir = tmp_path / "reflib"
    ref_dir.mkdir()
    _write_ref(ref_dir / "hg19.fa", {"chr1": "TTTTTTTTT"})
    _write_ref(ref_dir / "hs38_custom.fa", {"chr1": "ACGTRACGT"})
    res_back = _from(cfa, ref_dir, tmp_path / "o2", region="chr1:4")
    gvcf_back = tmp_path / "o2" / "sample.g.vcf.gz"
    assert res_back.outputs[0].path == str(gvcf_back)
    with gzip.open(gvcf_back, "rb") as raw_gz:
        assert b"\r\n" not in raw_gz.read()
    assert _query(gvcf_back, "%POS\t%END\n") == ["4\t4"]

    with pytest.raises(api.CommandFailed, match="Invalid region interval"):
        _from(cfa, ref, tmp_path / "o3", region="chr1:8-2")
    _to(gvcf, ref, tmp_path / "o4", region="chr1:4")
    assert _read_cfa(tmp_path / "o4" / "sample.cfa.gz")[1] == {"chr1:4-4": "T"}
    with pytest.raises(api.CommandFailed, match="Malformed region specification"):
        _to(gvcf, ref, tmp_path / "o5", region="chr1:abc")

    # #1850: colon-containing contig names (e.g. hs38DH HLA contigs) round-trip cleanly.
    hla = "HLA-A*01:01:01:01"
    hla_ref = _write_ref(tmp_path / "hla.fa", {hla: "ACGTAC"})
    hla_body = (
        _blk(1, "A", 2, chrom=hla)
        + _rec(3, "G", "GTT,<NON_REF>", "0/1", chrom=hla)
        + _blk(4, "T", 6, chrom=hla)
    )
    hs1, hs2, _ = _roundtrip(
        tmp_path,
        hla_ref,
        _write_gvcf(tmp_path / "hla.g.vcf.gz", hla_body, {hla: 6}),
        "h",
    )
    assert hs1 == {hla: "ACgTAC", f"{hla}_3": "VV"} and hs2 == hs1


def test_1850_anchor_linkage_decomposed_ins_del_and_del_star(tmp_path: Path) -> None:
    """#1850: anchor-insertion linkage, decomposed ins+del (aDG), and <DEL>+/* extent."""
    ref = _write_ref(tmp_path / "r.fa", {"chr1": "ACGTA"})
    for tag, alt, gt, expected_row in [
        ("c_ag", "C,AG,<NON_REF>", "1/2", "1\tA\tAG,C,<NON_REF>\t1/2"),
        ("at_g", "AT,G,<NON_REF>", "1/2", "1\tA\tAT,G,<NON_REF>\t1/2"),
        ("cg", "CG,<NON_REF>", "0/1", "1\tA\tCG,<NON_REF>\t0/1"),
    ]:
        gvcf = _write_gvcf(
            tmp_path / f"{tag}.g.vcf.gz",
            _rec(1, "A", alt, gt) + _blk(2, "C", 5),
            {"chr1": 5},
        )
        s1, s2, gvcf2 = _roundtrip(tmp_path, ref, gvcf, tag)
        assert (
            s2 == s1 and _query(gvcf2, "%POS\t%REF\t%ALT\t[%GT]\n")[0] == expected_row
        )

    # Decomposed same-POS AC>A (0|1) + A>ATT (1|1) -> aDG + chr1_1=TT round-trips cleanly.
    ref3 = _write_ref(tmp_path / "r3.fa", {"chr1": "ACG"})
    dec_body = (
        _rec(1, "AC", "A,<NON_REF>", "0|1")
        + _rec(1, "A", "ATT,<NON_REF>", "1|1")
        + _blk(3, "G", 3)
    )
    ds1, ds2, _ = _roundtrip(
        tmp_path,
        ref3,
        _write_gvcf(tmp_path / "dec.g.vcf.gz", dec_body, {"chr1": 3}),
        "d",
    )
    assert ds1 == {"chr1": "aDG", "chr1_1": "TT"} and ds2 == ds1

    # <DEL> + spanning '*' preserves preceding deletion extent (AD--B, not ADHVB).
    star_body = _rec(1, "ACGTA", "A,<NON_REF>", "0/1") + _rec(
        2, "C", "<DEL>,*", "1/2", info="SVTYPE=DEL;END=4"
    )
    _to(
        _write_gvcf(tmp_path / "star.g.vcf.gz", star_body, {"chr1": 5}),
        ref,
        tmp_path / "st",
    )
    assert _read_cfa(tmp_path / "st" / "star.cfa.gz")[1] == {"chr1": "AD--B"}

    # #1850: complex deletion split by hom-ref (GAGDD--DHC) + adjacent deletions (-C-).
    ref_g = _write_ref(tmp_path / "rg.fa", {"chr1": "GTGCCCCCGC"})
    g_body = (
        _blk(1, "G", 1)
        + _rec(2, "TGCCCCCG", "AGCG,AGCC,<NON_REF>", "1/2")
        + _blk(10, "C", 10)
    )
    gs1, gs2, _ = _roundtrip(
        tmp_path,
        ref_g,
        _write_gvcf(tmp_path / "gag.g.vcf.gz", g_body, {"chr1": 10}),
        "g",
    )
    assert gs1 == {"chr1": "GAGDD--DHC"} and gs2 == gs1

    ref_a = _write_ref(tmp_path / "ra.fa", {"chr1": "ACA"})
    a_body = _rec(1, "AC", "C,<NON_REF>", "1/1") + _rec(2, "CA", "C,<NON_REF>", "1/1")
    as1, as2, _ = _roundtrip(
        tmp_path,
        ref_a,
        _write_gvcf(tmp_path / "aca.g.vcf.gz", a_body, {"chr1": 3}),
        "a",
    )
    assert as1 == {"chr1": "-C-"} and as2 == as1


def test_1850_ref_block_mismatch_undetermined_ins_haploid_het_and_csi_retire(
    tmp_path: Path,
) -> None:
    """#1850: ref-block REF check, N-insertion unread, haploid het rejection, stale CSI retire."""
    ref = _write_ref(tmp_path / "r.fa", {"chr1": "ACGTA"})
    with pytest.raises(api.CommandFailed, match="REF allele mismatch at chr1:1"):
        _to(
            _write_gvcf(tmp_path / "bad.g.vcf.gz", _blk(1, "C", 5), {"chr1": 5}),
            ref,
            tmp_path / "b1",
        )

    n_ins = _write_gvcf(
        tmp_path / "nins.g.vcf.gz",
        _blk(1, "A", 1) + _rec(2, "C", "CNN,<NON_REF>", "0/1") + _blk(3, "G", 5),
        {"chr1": 5},
    )
    _to(n_ins, ref, tmp_path / "n1")
    cfa_n = tmp_path / "n1" / "nins.cfa.gz"
    assert _read_cfa(cfa_n)[1] == {"chr1": "ANGTA"}
    _from(cfa_n, ref, tmp_path / "n2")
    out_gvcf = tmp_path / "n2" / "nins.g.vcf.gz"
    stale_csi = Path(f"{out_gvcf}.csi")
    stale_csi.write_bytes(b"stale")
    _from(cfa_n, ref, tmp_path / "n2")
    assert not stale_csi.exists() and Path(f"{out_gvcf}.tbi").is_file()

    het_cfa = tmp_path / "het.cfa"
    het_cfa.write_text(">chr1 [LN=5]\nRCGTA\n", encoding="ascii")
    with pytest.raises(api.CommandFailed, match="Heterozygous call"):
        _from(het_cfa, ref, tmp_path / "h1", haploid_contigs="chr1", verify_md5=False)

    # #1850: dotted filename preserves stem as sample ID, and implied_paths guards .fai/.gzi.
    dotted = tmp_path / "patient.v2.cfa"
    dotted.write_text(">chr1 [LN=5] [reference=r]\nACGTA\n", encoding="ascii")
    _from(dotted, ref, tmp_path / "dot", verify_md5=False)
    samples = run_command(
        ["bcftools", "query", "-l", str(tmp_path / "dot" / "patient.v2.g.vcf.gz")],
        capture_output=True,
    ).stdout.splitlines()
    assert samples == ["patient.v2"]
    implied_to = {
        p for _, p in api.ConsensusCfastaParams(input=n_ins, ref=ref).implied_paths()
    }
    implied_from = {
        p
        for _, p in api.ConsensusToGvcfParams(
            input=dotted, ref=tmp_path
        ).implied_paths()
    }
    assert {Path(f"{ref}.fai"), Path(f"{ref}.gzi")} <= implied_to
    assert {ref, Path(f"{ref}.fai"), Path(f"{ref}.gzi")} <= implied_from


def test_2618_overlapping_del_and_snv_marks_conflict_unread(tmp_path: Path) -> None:
    """PR #2618: a later SNV inside a spanning <DEL> marks the site unread ('N')."""
    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "ACGTACGT"})
    body = _rec(2, "C", "<DEL>", "1/1", info="SVTYPE=DEL;END=6") + _rec(
        4, "T", "A", "1/1"
    )
    gvcf = _write_gvcf(tmp_path / "del_snv.g.vcf.gz", body, {"chr1": 8})
    _to(gvcf, ref, tmp_path / "out")
    _, seqs = _read_cfa(tmp_path / "out" / "del_snv.cfa.gz")
    # Pos 2 is the anchor ('C'); pos 3,5,6 are hom-del ('-'); pos 4 conflicts -> 'N'.
    assert seqs == {"chr1": "NC-N--NN"}


def test_2618_manifest_cache_provenance_malformed_and_read_scope(
    tmp_path: Path,
) -> None:
    """PR #2618: cache manifest check validates provenance.reference, skips malformed
    sidecars, and obeys read_scope."""
    import json

    from wgsextract_cli.commands.consensus.cfasta import _manifest_matches_source
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import MANIFEST_SUFFIX, MANIFESTS_DIR

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    src = allowed / "sample.bam"
    src.write_bytes(b"bam-data")
    art = allowed / "sample_snp.indel.cnv.g.vcf.gz"
    art.write_bytes(b"gvcf-data")
    ref = allowed / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="ascii")
    other_ref = allowed / "other.fa"
    other_ref.write_text(">chr1\nTTTT\n", encoding="ascii")

    manifests = allowed / MANIFESTS_DIR
    manifests.mkdir()
    # Malformed neighboring manifests must be skipped, not raise.
    (manifests / f"list{MANIFEST_SUFFIX}").write_text("[]", encoding="utf-8")
    (manifests / f"bad_outputs{MANIFEST_SUFFIX}").write_text(
        json.dumps({"status": "ok", "outputs": 1, "inputs": []}), encoding="utf-8"
    )
    (manifests / f"bad_bytes{MANIFEST_SUFFIX}").write_bytes(b"\xff\xfe")

    art_desc = FileRecord.describe(art, role="output")
    src_desc = FileRecord.describe(src, role="input")
    ref_desc = FileRecord.describe(ref, role="reference")
    valid_doc = {
        "status": "ok",
        "outputs": [
            {
                "path": str(art),
                "size_bytes": art_desc.size_bytes,
                "mtime": art_desc.mtime,
                "fingerprint": art_desc.fingerprint,
            }
        ],
        "inputs": [
            {
                "path": str(src),
                "size_bytes": src_desc.size_bytes,
                "mtime": src_desc.mtime,
                "fingerprint": src_desc.fingerprint,
            }
        ],
        "provenance": {
            "reference": {
                "path": str(ref),
                "fingerprint": ref_desc.fingerprint,
            }
        },
    }
    valid_manifest = manifests / f"call{MANIFEST_SUFFIX}"
    valid_manifest.write_text(json.dumps(valid_doc), encoding="utf-8")

    # Matches provenance.reference even though ref is not in inputs; rejects wrong ref.
    assert _manifest_matches_source(art, src, ref=ref) is True
    assert _manifest_matches_source(art, src, ref=other_ref) is False

    # Symlinked manifest pointing outside read_scope is ignored.
    outside_manifest = outside / f"ext{MANIFEST_SUFFIX}"
    outside_manifest.write_text(json.dumps(valid_doc), encoding="utf-8")
    valid_manifest.unlink()
    (manifests / f"ext{MANIFEST_SUFFIX}").symlink_to(outside_manifest)
    with read_scope.limited_to_folders([allowed]):
        assert _manifest_matches_source(art, src, ref=ref) is False


def test_2618_cached_gvcf_checks_sex_and_delly_runtime_errors_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #2618: cached gVCF rejects mismatched effective sex, and Delly runtime
    failures propagate instead of silently falling back."""
    from types import SimpleNamespace

    from wgsextract_cli.commands.consensus import cfasta as cfasta_cmd
    from wgsextract_cli.core.utils import WGSExtractError

    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "A" * 60_000})
    assert cfasta_cmd._region_supports_delly_cnv(str(ref), None) is True
    assert cfasta_cmd._region_supports_delly_cnv(str(ref), "chr1:1-20000") is False

    # Delly runtime failure (e.g. OOM exit 137) must propagate.
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"bam")
    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path",
        lambda name: "/usr/bin/delly" if name == "delly" else None,
    )

    def _boom(_params: object) -> None:
        raise WGSExtractError("CNV calling failed with exit code 137")

    monkeypatch.setattr("wgsextract_cli.commands.call.all.run_call", _boom)
    params = api.ConsensusCfastaParams(input=bam, ref=ref, outdir=tmp_path)
    with pytest.raises(WGSExtractError, match="exit code 137"):
        cfasta_cmd._call_gvcf(params, str(ref), str(tmp_path))

    # Cached gVCF with sex=F is rejected when current effective sex is Male.
    import json

    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import MANIFEST_SUFFIX, MANIFESTS_DIR

    gvcf = _write_gvcf(
        tmp_path / "sample_snp.indel.cnv.g.vcf.gz",
        _blk(1, "A", 10),
        {"chr1": 60_000},
    )
    manifests = tmp_path / MANIFESTS_DIR
    manifests.mkdir(exist_ok=True)
    gvcf_desc = FileRecord.describe(gvcf, role="output")
    bam_desc = FileRecord.describe(bam, role="input")
    ref_desc = FileRecord.describe(ref, role="reference")
    (manifests / f"call{MANIFEST_SUFFIX}").write_text(
        json.dumps(
            {
                "status": "ok",
                "outputs": [
                    {
                        "path": str(gvcf),
                        "size_bytes": gvcf_desc.size_bytes,
                        "mtime": gvcf_desc.mtime,
                        "fingerprint": gvcf_desc.fingerprint,
                    }
                ],
                "inputs": [
                    {
                        "path": str(bam),
                        "size_bytes": bam_desc.size_bytes,
                        "mtime": bam_desc.mtime,
                        "fingerprint": bam_desc.fingerprint,
                    }
                ],
                "provenance": {
                    "reference": {
                        "path": str(ref),
                        "fingerprint": ref_desc.fingerprint,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.reference_evidence.parse_provenance",
        lambda line: (
            SimpleNamespace(sex="F", ploidy="GRCh38", region=None)
            if line.startswith("##fileformat")
            else None
        ),
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.sample_ploidy.ploidy_args",
        lambda *a, **kw: ["--ploidy", "GRCh38"],
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.metrics.sample_sex_evidence",
        lambda *a, **kw: ("Male", None, "Male"),
    )
    assert cfasta_cmd._cached_gvcf_valid(gvcf, params, str(ref), str(tmp_path)) is False


def test_2643_vectorized_gvcf_conversion_and_tally_edge_equivalence() -> None:
    """#2643: vectorized chunk boundaries, tally stats, and FASTA wrapping match reference semantics."""
    import io

    from wgsextract_cli.core.raw import _io as raw_io
    from wgsextract_cli.core.raw import fasta_to_gvcf, gvcf_to_fasta
    from wgsextract_cli.core.raw._io import InsertionContig

    # Exercise hom-ref runs, N-runs, IUPAC hets, hom-alt, ref-N, right-anchored
    # and reused-anchor deletions, and insertions right across a real 4 MiB chunk boundary.
    boundary = 4_194_304
    tail_ref = "ACGTACGTACNNNACGTACGTACGTACGTA"
    tail_cons = "ACGTa-GTACNNNR--CGTACGT-C-CGTA"
    ref_seq = ("ACGT" * ((boundary // 4) + 2)) + tail_ref
    cons_chars = list(ref_seq)
    cons_chars[100:250] = ["N"] * 150
    # Deletion anchored at boundary - 1 crossing directly into chunk 1 at boundary.
    cons_chars[boundary] = "-"
    tail_offset = boundary + 8
    cons_chars[tail_offset : tail_offset + len(tail_cons)] = list(tail_cons)
    cons_seq = "".join(cons_chars)
    ins_pos1 = tail_offset + 5
    insertions = {("chr1", ins_pos1): InsertionContig(seq="GG")}

    buf_io = io.StringIO()
    st = fasta_to_gvcf.FastaToGvcfStats()
    fasta_to_gvcf._emit_contig_gvcf(
        "chr1",
        ref_seq,
        cons_seq,
        region_start1=1,
        insertions=insertions,
        consumed=set(),
        haploid=False,
        emit_nocall_blocks=True,
        out_stream=buf_io,
        stats=st,
    )
    lines = buf_io.getvalue().splitlines()
    # First ref block runs 1..100, nocall block 101..250, ref block 251..(boundary-1),
    # and boundary deletion anchored at 1-based position `boundary` (0-based `boundary - 1`).
    assert lines[0] == "chr1\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=100\tGT\t0/0"
    assert lines[1] == "chr1\t101\t.\tA\t<NON_REF>\t.\t.\tEND=250\tGT\t./."
    assert (
        lines[2] == f"chr1\t251\t.\tG\t<NON_REF>\t.\tPASS\tEND={boundary - 1}\tGT\t0/0"
    )
    assert lines[3] == f"chr1\t{boundary}\t.\tTA\tT,<NON_REF>\t.\tPASS\t.\tGT\t1/1"
    assert st.insertions_consumed == 1
    assert st.nocall_blocks_written == 2
    assert st.deletion_records >= 4

    # Verify _tally_contig_stats across a real 4 MiB boundary (sanitized, unsanitized, empty).
    raw_ref_tail = b"ACGTACGTNRacgt"
    cons_tail = b"AaCTRY-BNAaCGT"
    raw_ref = (b"ACGT" * (boundary // 4)) + raw_ref_tail
    cons_buf = bytearray(raw_ref)
    cons_buf[50:120] = b"N" * 70
    cons_buf[boundary - 2] = ord("R")
    cons_buf[boundary:] = cons_tail
    for sanitized in (True, False):
        ref_in = (
            gvcf_to_fasta._sanitize_ref_for_consensus(raw_ref) if sanitized else raw_ref
        )
        st_vec = gvcf_to_fasta.GvcfToFastaStats()
        gvcf_to_fasta._tally_contig_stats(
            cons_buf, ref_in, 2, st_vec, ref_sanitized=sanitized
        )
        # Check exact tallies against known edits:
        # 70 N's in prefix are unread; the 1 N in cons_tail aligns to a ref N
        # and is counted as ref_n_bases rather than unread_bases.
        # 1 R at boundary-2 + 2 het SNVs (R, Y) in cons_tail = 3 het SNVs
        # 1 '-' hom del, 1 'B' het del in cons_tail
        assert st_vec.unread_bases == 70
        assert st_vec.ref_n_bases == 1
        assert st_vec.called_hom_del_bases == 1
        assert st_vec.called_het_del_bases == 1
        assert st_vec.called_het_snvs == 3
        exp_tail_hom_alt = sum(
            1
            for c, r in zip(cons_tail.upper(), ref_in[boundary:], strict=True)
            if c != r and c in b"ACGT"
        )
        assert st_vec.called_hom_alt_snvs == exp_tail_hom_alt
        assert st_vec.called_ref_bases == (
            len(cons_buf) - 70 - 1 - 1 - 1 - 3 - exp_tail_hom_alt
        )
        assert st_vec.insertion_contigs == 2

    empty_st = gvcf_to_fasta.GvcfToFastaStats()
    gvcf_to_fasta._tally_contig_stats(bytearray(), b"", 0, empty_st, ref_sanitized=True)
    assert empty_st.total_ref_bases == 0 and empty_st.contigs_written == 1

    # Verify vectorized write_wrapped_sequence matches exact 80-col wrapping on small and >1600 bp inputs.
    for seq_len in (0, 1, 80, 81, 1600, 1601, 2000):
        payload = bytearray((b"ACGT" * ((seq_len // 4) + 1))[:seq_len])
        out_io = io.StringIO()
        raw_io.write_wrapped_sequence(out_io, payload)
        expected = "".join(
            payload[off : off + 80].decode("ascii") + "\n"
            for off in range(0, seq_len, 80)
        )
        assert out_io.getvalue() == expected


def test_write_wrapped_sequence_non_ascii_preflight_and_str_fallback() -> None:
    """Invalid non-ASCII byte buffers must fail before writing any FASTA lines."""
    import io

    from wgsextract_cli.core.raw import _io as raw_io

    invalid_payloads: list[bytes | bytearray | memoryview] = [
        b"A" * 1600 + b"\xff",
        bytearray(b"A" * 1600 + b"\xff"),
        memoryview(b"A" * 1600 + b"\xff"),
        b"A" * 10 + b"\xff",
        memoryview(b"A" * 10 + b"\xff"),
    ]
    for bad in invalid_payloads:
        stream = io.StringIO()
        with pytest.raises(UnicodeDecodeError):
            raw_io.write_wrapped_sequence(stream, bad)
        assert stream.getvalue() == ""

    # Valid memoryview inputs (both below and above the 1600-byte vectorization threshold).
    for seq_len in (20, 1620):
        raw_bytes = (b"ACGT" * ((seq_len // 4) + 1))[:seq_len]
        stream = io.StringIO()
        raw_io.write_wrapped_sequence(stream, memoryview(raw_bytes))
        expected = "".join(
            raw_bytes[off : off + 80].decode("ascii") + "\n"
            for off in range(0, seq_len, 80)
        )
        assert stream.getvalue() == expected

    # Non-ASCII str inputs wrap by character for both short and long payloads.
    for text in ("A" * 79 + "é" + "C" * 5, "A" * 1600 + "é" + "C" * 5):
        stream = io.StringIO()
        raw_io.write_wrapped_sequence(stream, text)
        expected = "".join(
            text[off : off + 80] + "\n" for off in range(0, len(text), 80)
        )
        assert stream.getvalue() == expected


def test_cfasta_reads_female_evidence_after_the_fileformat_line(tmp_path: Path) -> None:
    from wgsextract_cli.core.reference_evidence import Provenance

    ref = _write_ref(tmp_path / "ref.fa", {"chr1": "ACGT", "chrY": "ACGT"})
    gvcf = _write_gvcf(
        tmp_path / "sample.g.vcf.gz",
        _rec(1, "A", "G,<NON_REF>", "0/1")
        + _rec(2, "C", "T,<NON_REF>", "1/1", chrom="chrY"),
        {"chr1": 4, "chrY": 4},
        extra_header=Provenance("bcftools", "1.20", "GQ", sex="F").header() + "\n",
    )
    outdir = tmp_path / "out"
    _run_cli(
        "consensus",
        "cfasta",
        "--input",
        str(gvcf),
        "--ref",
        str(ref),
        "--outdir",
        str(outdir),
    )
    _, sequences = _read_cfa(outdir / "sample.cfa.gz")
    assert set(sequences) == {"chr1"}


def test_cfasta_omits_missing_empty_and_female_y_contigs(tmp_path: Path) -> None:
    """Missing/empty contigs (Y, MT, alt contigs) and female Y are omitted from cFASTA."""
    from wgsextract_cli.core.raw.gvcf_to_fasta import gvcf_to_consensus_fasta
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader

    ref = _write_ref(
        tmp_path / "ref.fa",
        {
            "chr1": "ACGTACGT",
            "chrY": "ACGTACGT",
            "chrM": "TTTTGGGG",
            "chr1_KI270706v1_random": "GGGGAAAA",
        },
    )
    # Source gVCF has calls on chr1 and a stray call on chrY, zero entries on chrM and alt contig.
    gvcf = _write_gvcf(
        tmp_path / "female.g.vcf.gz",
        "".join(
            [
                _rec(1, "A", "G,<NON_REF>", "0/1", chrom="chr1"),
                _rec(2, "C", "T,<NON_REF>", "1/1", chrom="chrY"),
            ]
        ),
        {"chr1": 8, "chrY": 8, "chrM": 8, "chr1_KI270706v1_random": 8},
    )
    out_cfa = tmp_path / "female.cfa"
    with out_cfa.open("w", encoding="utf-8") as fh:
        stats = gvcf_to_consensus_fasta(
            str(gvcf),
            str(ref),
            fh,
            sample_label="S1",
            omit_contigs={"chrY"},
        )
    assert stats.contigs_written == 1
    with ConsensusFastaReader(out_cfa) as reader:
        contigs = [hdr.name for hdr, _seq, _ins in reader.iter_contigs()]
    assert contigs == ["chr1"]


@needs_htslib
def test_3161_legacy_offset_matches_explicit_slice(tmp_path):
    import io

    from wgsextract_cli.core.raw.fasta_to_gvcf import consensus_fasta_to_gvcf

    ref = tmp_path / "reference.fa"
    ref.write_text(">chr1\n" + "A" * 1000 + "\n")
    run_command(["samtools", "faidx", str(ref)], capture_output=True)
    outputs = []
    for header in ("chr1:500", "chr1:500-502"):
        fasta = tmp_path / "slice.cfa"
        fasta.write_text(f">{header}\nAAA\n")
        output = io.StringIO()
        consensus_fasta_to_gvcf(str(fasta), str(ref), output, sample="sample")
        outputs.append(
            [
                line
                for line in output.getvalue().splitlines()
                if not line.startswith("#")
            ]
        )
    assert outputs[0] == outputs[1]
    assert outputs[0][0].split("\t")[1] == "500"
