"""Preflight and execution parity tests for ``extract/y-mt-extract`` (YFull preset)."""

from __future__ import annotations

import random
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from tests.htslib_helpers import (
    T2T_CONTIGS,
    needs_tools,
    run_wgsextract,
    sam_to_bam,
    write_fasta,
)
from tests.server_helpers import _serve
from tests.test_server_contracts import validate
from wgsextract_cli.commands import _extract_yfull
from wgsextract_cli.commands._readiness_tools import command_tools
from wgsextract_cli.core import bwa_mem2, dependencies, read_scope
from wgsextract_cli.core.optional_tools import missing_tools
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.utils import UsageError, run_command

_HG38_HEADER = [
    "@HD\tVN:1.6\tSO:coordinate",
    "@SQ\tSN:chr1\tLN:248956422",
    "@SQ\tSN:chrY\tLN:57227415",
    "@SQ\tSN:chrM\tLN:16569",
]
_T2T_HEADER = ["@HD\tVN:1.6\tSO:coordinate"] + [
    f"@SQ\tSN:{name}\tLN:{length}" for name, length in T2T_CONTIGS.items()
]


def _install_t2t_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install a valid BGZF-compressed, indexed T2T CHM13 v2.0 stand-in."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True, exist_ok=True)
    plain = tmp_path / "chm13v2.0.fa"
    plain.write_text(
        ">chr1\n"
        + "A" * 200
        + "\n>chrY\n"
        + "C" * 200
        + "\n>chrM\n"
        + "G" * 200
        + "\n",
        encoding="utf-8",
    )
    t2t_gz = genomes / "chm13v2.0.fa.gz"
    with t2t_gz.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
    run_command(["samtools", "faidx", str(t2t_gz)])
    run_command(["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)])
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    return ref_lib


def _tool_hider(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Return a mutable set of tool names reported missing by ``get_tool_path``."""
    missing: set[str] = set()
    original = dependencies.get_tool_path

    def fake_get_tool_path(name: str, *, fresh: bool = False) -> str | None:
        return None if name in missing else original(name, fresh=fresh)

    monkeypatch.setattr(dependencies, "get_tool_path", fake_get_tool_path)
    return missing


def _cram_from_bam(bam: str, fasta: Path, cram: Path) -> Path:
    run_command(["samtools", "view", "-C", "-T", str(fasta), "-o", str(cram), bam])
    run_command(["samtools", "index", str(cram)])
    return cram


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
@pytest.mark.parametrize("route", ["/estimate", "/estimate?check_dependencies=1"])
@pytest.mark.parametrize("as_cram", [False, True])
def test_2188_yfull_t2t_ont_blocks_when_minimap2_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    as_cram: bool,
) -> None:
    """Non-T2T ONT BAM/CRAM blocks Start when minimap2 is missing, even with T2T installed."""
    _install_t2t_library(tmp_path, monkeypatch)
    source_fasta = write_fasta(
        tmp_path / "src.fa",
        {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )
    ont_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:500",
            "@SQ\tSN:chrY\tLN:500",
            "@SQ\tSN:chrM\tLN:500",
            "@RG\tID:ont1\tSM:s1\tPL:ONT",
            f"ont_read_1\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}\tRG:Z:ont1",
        ],
        tmp_path / "ont.bam",
    )
    alignment = (
        str(_cram_from_bam(ont_bam, source_fasta, tmp_path / "ont.cram"))
        if as_cram
        else ont_bam
    )

    # command_tools() includes minimap2 for non-T2T ONT --t2t.
    assert "minimap2" in command_tools(
        Namespace(
            _command="extract y-mt-extract",
            input=Path(alignment),
            ref=source_fasta if as_cram else None,
            t2t=True,
        )
    )

    hidden = _tool_hider(monkeypatch)
    hidden.add("minimap2")
    with _serve(tmp_path, [tmp_path], network="off") as client:
        params: dict[str, object] = {
            "input": alignment,
            "outdir": str(tmp_path),
            "t2t": True,
        }
        if as_cram:
            params["ref"] = str(source_fasta)
        status, blocked = client.request(
            "POST", route, {"op": "extract/y-mt-extract", "params": params}
        )
        assert status == 200 and not blocked["ready"], blocked
        validate(blocked, "Estimate")
        missing = [d for d in blocked["diagnostics"] if d["code"] == "tool_missing"]
        assert len(missing) == 1
        assert missing[0]["severity"] == "error"
        assert missing[0]["tool"] == "minimap2"
        assert client.request("GET", "/jobs")[1]["jobs"] == []

        # With minimap2 present (even if bwa is missing), ONT T2T preflight is ready.
        hidden.clear()
        hidden.add("bwa")
        status, ready = client.request(
            "POST", route, {"op": "extract/y-mt-extract", "params": params}
        )
        assert status == 200 and ready["ready"], ready


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_t2t_mapper_selection_across_read_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YFull T2T preflight checks bwa for short/paired/Ultima reads and minimap2 for ONT/SE PacBio."""
    _install_t2t_library(tmp_path, monkeypatch)

    # 1. Short paired-end BAM -> needs bwa (not minimap2).
    short_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
        ],
        tmp_path / "short.bam",
    )
    # 2. ONT BAM without @RG PL, identified by ONT UUID read name -> needs minimap2.
    ont_qname_bam = sam_to_bam(
        _HG38_HEADER
        + [
            f"01234567-89ab-cdef-0123-456789abcdef\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}",
        ],
        tmp_path / "ont_qname.bam",
    )
    # 3. Single-end PacBio BAM -> needs minimap2.
    pb_se_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
            f"m64001_1/1/ccs\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
        ],
        tmp_path / "pb_se.bam",
    )
    # 4. Paired PacBio-labelled BAM -> realign falls back to short-read bwa.
    pb_pe_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb2\tSM:s1\tPL:PACBIO",
            f"pe1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb2",
            f"pe1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb2",
        ],
        tmp_path / "pb_pe.bam",
    )

    hidden = _tool_hider(monkeypatch)
    with _serve(tmp_path, [tmp_path], network="off") as client:
        for bam, required_mapper, other_mapper in (
            (short_bam, "bwa", "minimap2"),
            (ont_qname_bam, "minimap2", "bwa"),
            (pb_se_bam, "minimap2", "bwa"),
            (pb_pe_bam, "bwa", "minimap2"),
        ):
            body = {
                "op": "extract/y-mt-extract",
                "params": {"input": bam, "outdir": str(tmp_path), "t2t": True},
            }
            hidden.clear()
            hidden.add(required_mapper)
            if required_mapper == "minimap2":
                hidden.add("pbmm2")
            status, blocked = client.request(
                "POST", "/estimate?check_dependencies=1", body
            )
            assert status == 200 and not blocked["ready"], (bam, blocked)
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == required_mapper
                for d in blocked["diagnostics"]
            ), (bam, blocked)

            hidden.clear()
            hidden.add(other_mapper)
            status, ready = client.request(
                "POST", "/estimate?check_dependencies=1", body
            )
            assert status == 200 and ready["ready"], (bam, ready)


@needs_tools("samtools")
def test_2188_yfull_non_realign_paths_do_not_require_t2t_or_mappers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already-T2T (t2t=True) and non-T2T (t2t=False) only need samtools, not T2T FASTA or mappers."""
    empty_lib = tmp_path / "empty_refs"
    (empty_lib / "genomes").mkdir(parents=True)
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(empty_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(empty_lib),
    )
    hidden = _tool_hider(monkeypatch)
    hidden.update({"bwa", "minimap2"})

    t2t_bam = sam_to_bam(_T2T_HEADER, tmp_path / "already_t2t.bam")
    hg38_bam = sam_to_bam(_HG38_HEADER, tmp_path / "hg38.bam")

    assert command_tools(
        Namespace(_command="extract y-mt-extract", input=Path(t2t_bam), t2t=True)
    ) == ["samtools"]
    assert command_tools(
        Namespace(_command="extract y-mt-extract", input=Path(hg38_bam), t2t=False)
    ) == ["samtools"]

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for bam, use_t2t in ((t2t_bam, True), (hg38_bam, False)):
            status, report = client.request(
                "POST",
                "/estimate?check_dependencies=1",
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": bam,
                        "outdir": str(tmp_path),
                        "t2t": use_t2t,
                    },
                },
            )
            assert status == 200 and report["ready"], (bam, use_t2t, report)


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_preflight_blocks_index_sort_contigs_and_read_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unindexed, unsorted, mixed-platform, unpaired-short, ARM64-Ultima, and no-Y inputs block Start."""
    _install_t2t_library(tmp_path, monkeypatch)

    # Unindexed BAM (missing .bai).
    unindexed = Path(sam_to_bam(_HG38_HEADER, tmp_path / "unindexed.bam"))
    Path(f"{unindexed}.bai").unlink()

    # Unsorted BAM.
    unsorted_sam = tmp_path / "unsorted.sam"
    unsorted_sam.write_text(
        "@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:chr1\tLN:248956422\n"
        "@SQ\tSN:chrY\tLN:57227415\n@SQ\tSN:chrM\tLN:16569\n",
        encoding="utf-8",
    )
    unsorted = tmp_path / "unsorted.bam"
    run_command(["samtools", "view", "-b", "-o", str(unsorted), str(unsorted_sam)])

    # Mixed platforms (@RG PL:ONT + @RG PL:ILLUMINA).
    mixed = sam_to_bam(
        _HG38_HEADER + ["@RG\tID:r1\tSM:s1\tPL:ONT", "@RG\tID:r2\tSM:s1\tPL:ILLUMINA"],
        tmp_path / "mixed.bam",
    )

    # Single-end short reads (flag 0, no ONT/PacBio/Ultima platform).
    unpaired = sam_to_bam(
        _HG38_HEADER + [f"se_1\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}"],
        tmp_path / "unpaired.bam",
    )

    # Single-end Ultima reads (flag 0, @RG PL:ULTIMA).
    ultima = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:u1\tSM:s1\tPL:ULTIMA",
            f"ug_1\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:u1",
        ],
        tmp_path / "ultima.bam",
    )

    # Non-T2T BAM with no Y chromosome contig in @SQ.
    no_y_hg38 = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "no_y_hg38.bam",
    )
    # Already-T2T BAM with no Y chromosome contig in @SQ (primary scope works on chrM).
    no_y_t2t = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248387328",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "no_y_t2t.bam",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for params, expected_code in (
            ({"input": str(unindexed), "t2t": True}, "index_missing"),
            ({"input": str(unindexed), "t2t": False}, "index_missing"),
            (
                {"input": str(unsorted), "t2t": True},
                "alignment_not_coordinate_sorted",
            ),
            ({"input": str(mixed), "t2t": True}, "mixed_platforms"),
            ({"input": str(unpaired), "t2t": True}, "unpaired_short_reads"),
            ({"input": str(no_y_hg38), "t2t": True}, "missing_y_contig"),
            (
                {"input": str(no_y_hg38), "t2t": False, "y_scope": "associated"},
                "missing_y_contig",
            ),
        ):
            status, report = client.request(
                "POST",
                "/estimate?check_dependencies=1",
                {
                    "op": "extract/y-mt-extract",
                    "params": {"outdir": str(tmp_path), **params},
                },
            )
            assert status == 200 and not report["ready"], (expected_code, report)
            validate(report, "Estimate")
            assert any(
                d["code"] == expected_code and d["severity"] == "error"
                for d in report["diagnostics"]
            ), (expected_code, report)

        # Primary-scope extraction without chrY stays ready (already-T2T or t2t=False).
        for params in (
            {"input": str(no_y_t2t), "t2t": True},
            {"input": str(no_y_hg38), "t2t": False, "y_scope": "primary"},
        ):
            status, ok = client.request(
                "POST",
                "/estimate?check_dependencies=1",
                {
                    "op": "extract/y-mt-extract",
                    "params": {"outdir": str(tmp_path), **params},
                },
            )
            assert status == 200 and ok["ready"], (params, ok)

        # Single-end Ultima is NOT blocked as unpaired short reads; ARM64 GATK block is honored.
        monkeypatch.setattr(
            "wgsextract_cli.server.preflight_yfull.tool_unsupported_reason",
            lambda _tool: None,
        )
        status, ultima_ok = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": ultima, "outdir": str(tmp_path), "t2t": True},
            },
        )
        assert status == 200 and ultima_ok["ready"], ultima_ok

        monkeypatch.setattr(
            "wgsextract_cli.server.preflight_yfull.tool_unsupported_reason",
            lambda tool: "GATK unsupported on Linux ARM64" if tool == "gatk" else None,
        )
        status, ultima_arm64 = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": ultima, "outdir": str(tmp_path), "t2t": True},
            },
        )
        assert status == 200 and not ultima_arm64["ready"], ultima_arm64
        assert any(
            d["code"] == "platform_unsupported" for d in ultima_arm64["diagnostics"]
        )


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_preflight_ref_mismatches_for_bam_and_cram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clashing BAM --ref and unindexed CRAM --ref with Y-associated contigs block Start."""
    _install_t2t_library(tmp_path, monkeypatch)

    # BAM with explicit indexed FASTA whose chr1 length clashes -> reference_mismatch.
    hg38_bam = sam_to_bam(_HG38_HEADER, tmp_path / "hg38.bam")
    wrong_fasta = write_fasta(tmp_path / "wrong.fa", {"chr1": "A" * 500})
    run_command(["samtools", "faidx", str(wrong_fasta)])

    # GRCh38 CRAM with chrY_KI270740v1_random and unindexed explicit source FASTA.
    ki_header = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:248956422",
        "@SQ\tSN:chrY\tLN:57227415",
        "@SQ\tSN:chrM\tLN:16569",
        "@SQ\tSN:chrY_KI270740v1_random\tLN:37240\tM5:69e42252aead509bf56f1ea6fda91405",
    ]
    ki_bam = sam_to_bam(ki_header, tmp_path / "ki.bam")
    src_fa = write_fasta(
        tmp_path / "ki_src.fa",
        {"chr1": "A" * 100, "chrY": "C" * 100, "chrM": "G" * 100},
    )
    run_command(["samtools", "faidx", str(src_fa)])
    ki_cram = _cram_from_bam(ki_bam, src_fa, tmp_path / "ki.cram")
    Path(f"{src_fa}.fai").unlink()

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, bam_clash = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": hg38_bam,
                    "ref": str(wrong_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not bam_clash["ready"], bam_clash
        assert any(
            d["code"] == "reference_mismatch" and d["severity"] == "error"
            for d in bam_clash["diagnostics"]
        )

        status, cram_unindexed_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(ki_cram),
                    "ref": str(src_fa),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not cram_unindexed_ref["ready"], cram_unindexed_ref
        assert any(
            d["code"] == "reference_metadata_unavailable" and d["severity"] == "error"
            for d in cram_unindexed_ref["diagnostics"]
        )


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_t2t_female_sample_ready_in_preflight_and_extracts_mtdna(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Female samples (0 chrY reads, paired chrM reads) pass preflight and extract mtDNA on T2T."""
    rng = random.Random(19)
    seqs = {
        c: "".join(rng.choice("ACGT") for _ in range(3000))
        for c in ("chr1", "chrY", "chrM")
    }
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    plain = write_fasta(tmp_path / "chm13v2.0.fa", seqs)
    t2t_gz = genomes / "chm13v2.0.fa.gz"
    with t2t_gz.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
    run_command(["samtools", "faidx", str(t2t_gz)])
    run_command(["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)])
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )

    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:3000",
        "@SQ\tSN:chrY\tLN:3000",
        "@SQ\tSN:chrM\tLN:3000",
    ]
    mt = seqs["chrM"]
    for i, start in enumerate(range(100, 1500, 300)):
        mate = start + 200
        lines += [
            f"mt_{i}\t99\tchrM\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
            f"{mt[start : start + 100]}\t{'I' * 100}",
            f"mt_{i}\t147\tchrM\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
            f"{mt[mate : mate + 100]}\t{'I' * 100}",
        ]
    female_bam = sam_to_bam(lines, tmp_path / "female.bam")
    run_wgsextract("sample", "set", "--input", female_bam, "--sex", "Female")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": female_bam, "outdir": str(tmp_path), "t2t": True},
            },
        )
        assert status == 200 and report["ready"], report

    out = tmp_path / "out_female"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        female_bam,
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "female_Y_MT_T2T.bam"
    assert final.is_file()
    names = {
        line.split("\t")[0]
        for line in run_command(
            ["samtools", "view", str(final)], capture_output=True
        ).stdout.splitlines()
    }
    assert names and all(name.startswith("mt_") for name in names)


@needs_tools("samtools", "bgzip")
def test_2188_yfull_t2t_execution_respects_read_scope_for_symlinked_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a server job's read scope, T2T execution refuses a T2T FASTA symlinked outside."""
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    # Build a real T2T FASTA in ``outside`` and symlink it into ``allowed``'s ref library.
    plain = outside / "chm13v2.0.fa"
    plain.write_text(">chrY\n" + "C" * 200 + "\n", encoding="utf-8")
    outside_t2t = outside / "chm13v2.0.fa.gz"
    with outside_t2t.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
    run_command(["samtools", "faidx", str(outside_t2t)])
    run_command(
        ["samtools", "dict", str(outside_t2t), "-o", reference_dict_path(outside_t2t)]
    )

    ref_lib = allowed / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    link_fasta = genomes / "chm13v2.0.fa.gz"
    link_dir = allowed / "escape_ref_dir"
    try:
        link_fasta.symlink_to(outside_t2t)
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")

    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )

    bam = sam_to_bam(_HG38_HEADER, allowed / "hg38.bam")

    # Outside a limited read scope (normal CLI), the symlink resolves.
    assert _extract_yfull.find_t2t_reference(None) == link_fasta
    assert _extract_yfull.find_t2t_reference(link_dir) == link_dir / "chm13v2.0.fa.gz"

    # Inside read_scope.limited_to_folders([allowed]), neither the symlinked FASTA
    # nor a symlinked --ref directory outside ``allowed`` may be followed.
    with read_scope.limited_to_folders([allowed]):
        assert _extract_yfull.find_t2t_reference(None) is None
        assert _extract_yfull.find_t2t_reference(link_dir) is None
        with pytest.raises(UsageError, match="T2T CHM13 v2.0"):
            run_wgsextract(
                "extract",
                "y-mt-extract",
                "--input",
                bam,
                "--outdir",
                str(allowed / "out"),
                "--t2t",
            )


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_t2t_preflight_does_not_decode_cram_without_confirmed_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unconfirmed CRAMs never decode records (avoiding htslib @SQ UR: fallback) while keeping @RG PL."""
    _install_t2t_library(tmp_path, monkeypatch)

    # Encode CRAMs using a FASTA in an unlinked location so local_reference() returns None.
    outside_ref_dir = tmp_path / "unconfigured_ref"
    outside_ref_dir.mkdir()
    source_fasta = write_fasta(
        outside_ref_dir / "src.fa",
        {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )

    cram_dir = tmp_path / "work"
    cram_dir.mkdir()
    base_sq = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:500",
        "@SQ\tSN:chrY\tLN:500",
        "@SQ\tSN:chrM\tLN:500",
    ]
    ont_cram = _cram_from_bam(
        sam_to_bam(
            base_sq
            + [
                "@RG\tID:r1\tSM:s1\tPL:ONT",
                f"r1\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}\tRG:Z:r1",
            ],
            tmp_path / "ont.bam",
        ),
        source_fasta,
        cram_dir / "ont.cram",
    )
    pb_cram = _cram_from_bam(
        sam_to_bam(
            base_sq
            + [
                "@RG\tID:p1\tSM:s1\tPL:PACBIO",
                f"m64001_1/1/ccs\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}\tRG:Z:p1",
            ],
            tmp_path / "pb.bam",
        ),
        source_fasta,
        cram_dir / "pb.cram",
    )
    # No @RG PL, with an ONT UUID read name that would only be discovered if records were decoded.
    no_pl_cram = _cram_from_bam(
        sam_to_bam(
            base_sq
            + [
                f"01234567-89ab-cdef-0123-456789abcdef\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}",
            ],
            tmp_path / "no_pl.bam",
        ),
        source_fasta,
        cram_dir / "no_pl.cram",
    )

    # Spy on the subprocess boundary to prove no samtools view/head decodes unconfirmed CRAMs.
    decode_commands: list[list[str]] = []
    real_popen = subprocess.Popen
    real_run = subprocess.run

    def _spy_popen(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and any(
            part in {"view", "head"} for part in cmd
        ):
            decode_commands.append([str(part) for part in cmd])
        return real_popen(cmd, *args, **kwargs)  # type: ignore[call-overload]

    def _spy_run(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and any(
            part in {"view", "head"} for part in cmd
        ):
            decode_commands.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", _spy_popen)
    monkeypatch.setattr(subprocess, "run", _spy_run)

    # Public planner skips CRAM record decoding when reference is None.
    no_pl_header = "\n".join(base_sq)
    assert (
        _extract_yfull.plan_yfull_realign(
            no_pl_cram, no_pl_header, contigs=["chrY"], reference=None, can_sample=True
        ).mapper
        == "bwa"
    )
    assert decode_commands == []

    hidden = _tool_hider(monkeypatch)
    hidden.add("pbmm2")

    # deps ready / command_tools preserves header-PL decisions without decoding records.
    assert _extract_yfull.yfull_realign_mapper(ont_cram) == "minimap2"
    assert _extract_yfull.yfull_realign_mapper(pb_cram) == "minimap2"
    assert _extract_yfull.yfull_realign_mapper(no_pl_cram) == "bwa"
    assert "minimap2" in command_tools(
        Namespace(_command="extract y-mt-extract", input=ont_cram, ref=None, t2t=True)
    )
    assert decode_commands == []

    # Server preflight keeps reference_unconfirmed and header-PL mapper checks without decoding.
    with _serve(tmp_path, [cram_dir, tmp_path / "refs"], network="off") as client:
        hidden.add("minimap2")
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, ont_report = client.request(
                "POST",
                route,
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": str(ont_cram),
                        "outdir": str(cram_dir),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not ont_report["ready"], ont_report
            codes = {d["code"] for d in ont_report["diagnostics"]}
            assert "reference_unconfirmed" in codes
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == "minimap2"
                for d in ont_report["diagnostics"]
            ), ont_report

        hidden.discard("minimap2")
        status, no_pl_report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(no_pl_cram),
                    "outdir": str(cram_dir),
                    "t2t": True,
                },
            },
        )
        assert status == 200, no_pl_report
        assert any(
            d["code"] == "reference_unconfirmed" for d in no_pl_report["diagnostics"]
        ), no_pl_report
    assert decode_commands == []


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_server_check_dependencies_does_not_resample_or_escape_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server /estimate?check_dependencies=1 samples Y/MT once and runs command_tools inside read_scope."""
    from wgsextract_cli.server import preflight as server_preflight

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    _install_t2t_library(allowed, monkeypatch)

    short_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
        ],
        allowed / "short.bam",
    )

    sample_calls = 0
    real_popen = subprocess.Popen

    def _counting_popen(cmd: object, *args: object, **kwargs: object) -> object:
        nonlocal sample_calls
        if isinstance(cmd, (list, tuple)) and "view" in cmd:
            sample_calls += 1
        return real_popen(cmd, *args, **kwargs)  # type: ignore[call-overload]

    scope_checks: list[tuple[bool, bool]] = []
    real_command_tools = command_tools

    def _checking_command_tools(options: Namespace) -> list[str]:
        scope_checks.append(
            (
                read_scope.may_follow(allowed / "short.bam"),
                read_scope.may_follow(outside / "secret.bam"),
            )
        )
        return real_command_tools(options)

    monkeypatch.setattr(subprocess, "Popen", _counting_popen)
    monkeypatch.setattr(server_preflight, "command_tools", _checking_command_tools)

    with _serve(tmp_path, [allowed], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": short_bam,
                    "outdir": str(allowed),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report

    assert sample_calls == 1
    assert scope_checks == [(True, False)]


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_t2t_mapper_equivalence_pbmm2_and_bwa_mem2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pbmm2 satisfies single-end PacBio (not ONT/paired) and bwa-mem2 satisfies short reads when auto would use it."""
    from wgsextract_cli.core.alignment import memory as alignment_memory

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    ref_lib = _install_t2t_library(allowed, monkeypatch)
    t2t_gz = ref_lib / "genomes" / "chm13v2.0.fa.gz"

    pb_se_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
            f"m64001_1/1/ccs\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
        ],
        allowed / "pb_se.bam",
    )
    pb_pe_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb2\tSM:s1\tPL:PACBIO",
            f"pe1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb2",
            f"pe1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb2",
        ],
        allowed / "pb_pe.bam",
    )
    ont_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:ont1\tSM:s1\tPL:ONT",
            f"ont1\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:ont1",
        ],
        allowed / "ont.bam",
    )
    short_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
        ],
        allowed / "short.bam",
    )

    overrides: dict[str, str | None] = {}
    original_get_tool_path = dependencies.get_tool_path

    def fake_get_tool_path(name: str, *, fresh: bool = False) -> str | None:
        if name in overrides:
            return overrides[name]
        return original_get_tool_path(name, fresh=fresh)

    monkeypatch.setattr(dependencies, "get_tool_path", fake_get_tool_path)

    # 1. Single-end PacBio: pbmm2 satisfies the mapper when minimap2 is absent.
    overrides.clear()
    overrides.update({"minimap2": None, "pbmm2": "/fake/pbmm2"})
    pb_opts = Namespace(
        _command="extract y-mt-extract", input=Path(pb_se_bam), t2t=True
    )
    pb_tools = command_tools(pb_opts)
    assert "pbmm2" in pb_tools and "minimap2" not in pb_tools
    assert missing_tools(pb_opts, pb_tools, fresh=True) == []

    with _serve(tmp_path, [allowed], network="off") as client:
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, pb_ready = client.request(
                "POST",
                route,
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": pb_se_bam,
                        "outdir": str(allowed),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and pb_ready["ready"], (route, pb_ready)

        # ONT still requires minimap2 even when pbmm2 is installed.
        status, ont_blocked = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": ont_bam, "outdir": str(allowed), "t2t": True},
            },
        )
        assert status == 200 and not ont_blocked["ready"], ont_blocked
        assert any(
            d["code"] == "tool_missing" and d.get("tool") == "minimap2"
            for d in ont_blocked["diagnostics"]
        )

        # Paired PacBio falls back to short-read alignment, so pbmm2 does not satisfy bwa.
        overrides.clear()
        overrides.update(
            {"bwa": None, "pbmm2": "/fake/pbmm2", "bwa-mem2": "/fake/bwa-mem2"}
        )
        status, pb_pe_blocked = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": pb_pe_bam, "outdir": str(allowed), "t2t": True},
            },
        )
        assert status == 200 and not pb_pe_blocked["ready"], pb_pe_blocked
        assert any(
            d["code"] == "tool_missing" and d.get("tool") == "bwa"
            for d in pb_pe_blocked["diagnostics"]
        )

        # 2. Short reads: without bwa-mem2 index on T2T, auto falls back to bwa (blocks).
        monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * 1024**3)
        status, no_idx_blocked = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": short_bam, "outdir": str(allowed), "t2t": True},
            },
        )
        assert status == 200 and not no_idx_blocked["ready"], no_idx_blocked
        assert any(
            d["code"] == "tool_missing" and d.get("tool") == "bwa"
            for d in no_idx_blocked["diagnostics"]
        )

        # With complete bwa-mem2 index on T2T and enough RAM, bwa-mem2 satisfies auto.
        for suffix in bwa_mem2.INDEX_SUFFIXES:
            Path(f"{t2t_gz}{suffix}").write_bytes(b"idx")

        short_opts = Namespace(
            _command="extract y-mt-extract", input=Path(short_bam), t2t=True
        )
        short_tools = command_tools(short_opts)
        assert "bwa-mem2" in short_tools and "bwa" not in short_tools
        assert missing_tools(short_opts, short_tools, fresh=True) == []

        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, mem2_ready = client.request(
                "POST",
                route,
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": short_bam,
                        "outdir": str(allowed),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and mem2_ready["ready"], (route, mem2_ready)

        # When RAM is too small for bwa-mem2, auto falls back to bwa (blocks when bwa absent).
        monkeypatch.setattr(alignment_memory, "available_memory", lambda: 1024**2)
        status, low_ram_blocked = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": short_bam, "outdir": str(allowed), "t2t": True},
            },
        )
        assert status == 200 and not low_ram_blocked["ready"], low_ram_blocked
        assert any(
            d["code"] == "tool_missing" and d.get("tool") == "bwa"
            for d in low_ram_blocked["diagnostics"]
        )

        # A bwa-mem2 index file symlinked outside the allowed folder is refused.
        monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * 1024**3)
        outside_idx = outside / "escape.pac"
        outside_idx.write_bytes(b"idx")
        pac_path = Path(f"{t2t_gz}.pac")
        pac_path.unlink()
        try:
            pac_path.symlink_to(outside_idx)
        except OSError:
            pass
        else:
            status, escape_blocked = client.request(
                "POST",
                "/estimate",
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": short_bam,
                        "outdir": str(allowed),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not escape_blocked["ready"], escape_blocked
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == "bwa"
                for d in escape_blocked["diagnostics"]
            )
