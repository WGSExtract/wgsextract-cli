"""#2686: reference auto-selection picks a contig-compatible FASTA when
multiple same-build references (Ensembl 1..22 and UCSC chr1..chr22) exist."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.alignment import metadata as alignment_metadata
from wgsextract_cli.core.ref_library import assets as ref_assets
from wgsextract_cli.core.ref_library import metadata_io as ref_metadata_io
from wgsextract_cli.core.ref_library import resolver as ref_resolver
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    read_dict_sequences,
    read_fai_lengths,
    reference_dict_path,
)
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceLibrary,
    reresolve_reference_for_build,
    resolve_metadata_reference,
)

_HG38_CHR1_LEN = 248956422
_HG38_CHR2_LEN = 242193529
_HG19_CHR1_LEN = 249250621


def _write_indexed_fasta(
    path: Path, contigs: dict[str, int], *, m5_fill: str = "a"
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(">dummy\nACGT\n", encoding="utf-8")
    Path(f"{path}.fai").write_text(
        "".join(f"{name}\t{length}\t7\t60\t61\n" for name, length in contigs.items()),
        encoding="utf-8",
    )
    dict_path = path.with_name(
        path.name.removesuffix(".fa.gz").removesuffix(".fa") + ".dict"
    )
    dict_path.write_text(
        "@HD\tVN:1.0\n"
        + "".join(
            f"@SQ\tSN:{name}\tLN:{length}\tM5:{m5_fill * 32}\n"
            for name, length in contigs.items()
        ),
        encoding="utf-8",
    )
    return path


def _dual_hg38_library(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Install both Ensembl hs38d1s.fa.gz (1..22) and UCSC hs38DH.fa.gz (chr1..chr22)."""
    root = tmp_path / "reflib"
    genomes = root / "genomes"
    ensembl = _write_indexed_fasta(
        genomes / "hs38d1s.fa.gz",
        {"1": _HG38_CHR1_LEN, "2": _HG38_CHR2_LEN},
        m5_fill="1",
    )
    ucsc = _write_indexed_fasta(
        genomes / "hs38DH.fa.gz",
        {"chr1": _HG38_CHR1_LEN, "chr2": _HG38_CHR2_LEN},
        m5_fill="2",
    )
    return root, ensembl, ucsc


def _sam_header(contigs: dict[str, int], *, m5_fill: str = "2") -> str:
    return "@HD\tVN:1.6\tSO:coordinate\n" + "".join(
        f"@SQ\tSN:{name}\tLN:{length}\tM5:{m5_fill * 32}\n"
        for name, length in contigs.items()
    )


def test_2686_dual_installed_hg38_selects_ucsc_and_ensembl_when_md5_is_none(
    tmp_path: Path, monkeypatch
) -> None:
    root, ensembl, ucsc = _dual_hg38_library(tmp_path)
    ucsc_input = tmp_path / "ucsc.cram"
    ensembl_input = tmp_path / "ensembl.cram"
    ucsc_input.write_bytes(b"")
    ensembl_input.write_bytes(b"")

    ucsc_header = _sam_header(
        {"chr1": _HG38_CHR1_LEN, "chr2": _HG38_CHR2_LEN}, m5_fill="2"
    )
    ensembl_header = _sam_header(
        {"1": _HG38_CHR1_LEN, "2": _HG38_CHR2_LEN}, m5_fill="1"
    )

    def _forbid_samtools(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("samtools must not be called when header is provided")

    monkeypatch.setattr(ref_resolver, "get_bam_header", _forbid_samtools)
    monkeypatch.setattr(alignment_metadata, "get_bam_header", _forbid_samtools)

    ucsc_lib = ReferenceLibrary(
        root,
        None,
        skip_full_search=True,
        input_path=ucsc_input,
        verify_download=False,
        header=ucsc_header,
    )
    ensembl_lib = ReferenceLibrary(
        root,
        None,
        skip_full_search=True,
        input_path=ensembl_input,
        verify_download=False,
        header=ensembl_header,
    )

    assert ucsc_lib.fasta == str(ucsc)
    assert ensembl_lib.fasta == str(ensembl)


def test_2686_reresolve_picks_contig_compatible_fasta_without_exact_signature_match(
    tmp_path: Path,
) -> None:
    """Even when the input's signature matches neither FASTA (e.g. a subset
    alignment or VCF, or build-mismatch reresolve from hg19), reresolve must
    pick the contig-compatible same-build FASTA."""
    root, ensembl, ucsc = _dual_hg38_library(tmp_path)
    hg19 = _write_indexed_fasta(
        root / "genomes" / "hg19.fa.gz",
        {"chr1": _HG19_CHR1_LEN},
        m5_fill="9",
    )

    subset_ucsc_header = _sam_header({"chr1": _HG38_CHR1_LEN}, m5_fill="2")
    subset_ensembl_header = _sam_header({"1": _HG38_CHR1_LEN}, m5_fill="1")

    # Same-build guess (hs38d1s) must swap to hs38DH for a UCSC chr1 input.
    assert reresolve_reference_for_build(
        root, str(ensembl), "hg38", header=subset_ucsc_header
    ) == str(ucsc)
    # Same-build guess (hs38DH) must swap to hs38d1s for an Ensembl 1 input.
    assert reresolve_reference_for_build(
        root, str(ucsc), "hg38", header=subset_ensembl_header
    ) == str(ensembl)
    # Cross-build reresolve from hg19 must pick the contig-compatible hg38 FASTA.
    assert reresolve_reference_for_build(
        root, str(hg19), "hg38", header=subset_ucsc_header
    ) == str(ucsc)
    assert reresolve_reference_for_build(
        root, str(hg19), "hg38", header=subset_ensembl_header
    ) == str(ensembl)


def test_2686_probe_mode_selects_contig_compatible_fasta_without_samtools(
    tmp_path: Path, monkeypatch
) -> None:
    root, ensembl, ucsc = _dual_hg38_library(tmp_path)
    sample = tmp_path / "sample.cram"
    sample.write_bytes(b"")
    ucsc_header = _sam_header({"chr1": _HG38_CHR1_LEN}, m5_fill="2")
    ensembl_header = _sam_header({"1": _HG38_CHR1_LEN}, m5_fill="1")

    def _forbid_samtools(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("probe mode must never invoke samtools")

    monkeypatch.setattr(ref_resolver, "get_bam_header", _forbid_samtools)
    monkeypatch.setattr(alignment_metadata, "get_bam_header", _forbid_samtools)

    assert (
        resolve_metadata_reference(
            root, md5_sig=None, header=ucsc_header, input_path=sample
        ).fasta
        == ucsc
    )
    assert (
        resolve_metadata_reference(
            root, md5_sig=None, header=ensembl_header, input_path=sample
        ).fasta
        == ensembl
    )


@needs_tools("samtools")
def test_2686_real_bam_with_md5_none_and_no_header_selects_ucsc_hs38dh(
    tmp_path: Path,
) -> None:
    root, ensembl, ucsc = _dual_hg38_library(tmp_path)
    ucsc_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            f"@SQ\tSN:chr1\tLN:{_HG38_CHR1_LEN}\tM5:{'2' * 32}",
            f"@SQ\tSN:chr2\tLN:{_HG38_CHR2_LEN}\tM5:{'2' * 32}",
        ],
        tmp_path / "ucsc.bam",
    )
    ensembl_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            f"@SQ\tSN:1\tLN:{_HG38_CHR1_LEN}\tM5:{'1' * 32}",
            f"@SQ\tSN:2\tLN:{_HG38_CHR2_LEN}\tM5:{'1' * 32}",
        ],
        tmp_path / "ensembl.bam",
    )

    assert ReferenceLibrary(
        root,
        None,
        skip_full_search=True,
        input_path=ucsc_bam,
        verify_download=False,
    ).fasta == str(ucsc)
    assert ReferenceLibrary(
        root,
        None,
        skip_full_search=True,
        input_path=ensembl_bam,
        verify_download=False,
    ).fasta == str(ensembl)


def test_2686_vcf_partial_contig_overlap_loses_to_full_match(tmp_path: Path) -> None:
    """A VCF candidate missing declared input contigs gets partial rank (1), not full
    rank (2), so a same-build FASTA containing every declared contig wins."""
    root = tmp_path / "reflib"
    genomes = root / "genomes"
    partial = _write_indexed_fasta(
        genomes / "hg38.fa.gz",
        {"chr1": _HG38_CHR1_LEN},
        m5_fill="a",
    )
    complete = _write_indexed_fasta(
        genomes / "hs38DH.fa.gz",
        {"chr1": _HG38_CHR1_LEN, "chr2": _HG38_CHR2_LEN, "chrUn_alt": 50000},
        m5_fill="b",
    )
    vcf_header = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={_HG38_CHR1_LEN}>\n"
        f"##contig=<ID=chr2,length={_HG38_CHR2_LEN}>\n"
        "##contig=<ID=chrUn_alt,length=50000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )

    assert reresolve_reference_for_build(
        root, str(partial), "hg38", header=vcf_header
    ) == str(complete)

    # Mixed VCF header: length on chr1, lengthless ##contig=<ID=chr2>.
    # A FASTA missing chr2 must NOT get full rank (2), so complete wins.
    mixed_vcf_header = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={_HG38_CHR1_LEN}>\n"
        "##contig=<ID=chr2>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    assert reresolve_reference_for_build(
        root, str(partial), "hg38", header=mixed_vcf_header
    ) == str(complete)


def test_2686_metadata_less_first_guess_does_not_block_indexed_compatible_alternative(
    tmp_path: Path,
) -> None:
    """When the guessed same-build FASTA has no readable .fai/.dict (rank -1),
    an indexed compatible same-build alternative must win; if none exists, keep
    the unknown guess as fallback."""
    root = tmp_path / "reflib"
    genomes = root / "genomes"
    genomes.mkdir(parents=True)
    # Metadata-less guess: FASTA file exists, no .fai or .dict.
    unindexed_guess = genomes / "hs38d1s.fa.gz"
    unindexed_guess.write_text(">dummy\nACGT\n", encoding="utf-8")

    ucsc_header = _sam_header(
        {"chr1": _HG38_CHR1_LEN, "chr2": _HG38_CHR2_LEN}, m5_fill="2"
    )

    # With no indexed replacement, the metadata-less guess is preserved as fallback.
    assert reresolve_reference_for_build(
        root, str(unindexed_guess), "hg38", header=ucsc_header
    ) == str(unindexed_guess)

    # Once an indexed compatible alternative exists, it beats the metadata-less guess.
    indexed_ucsc = _write_indexed_fasta(
        genomes / "hs38DH.fa.gz",
        {"chr1": _HG38_CHR1_LEN, "chr2": _HG38_CHR2_LEN},
        m5_fill="2",
    )
    assert reresolve_reference_for_build(
        root, str(unindexed_guess), "hg38", header=ucsc_header
    ) == str(indexed_ucsc)


def test_2686_read_dict_sequences_streams_and_enforces_probe_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    fasta = allowed / "hs38DH.fa.gz"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    dict_path = Path(reference_dict_path(fasta))
    dict_path.write_text(
        "@HD\tVN:1.0\n"
        f"@SQ\tSN:chr1\tLN:{_HG38_CHR1_LEN}\tM5:{'2' * 32}\n"
        f"@SQ\tSN:chr2\tLN:{_HG38_CHR2_LEN}\tM5:{'3' * 32}\n",
        encoding="utf-8",
    )

    with read_scope.limited_to_folders([allowed]):
        # Worker mode streams @SQ lines.
        rows = read_dict_sequences(fasta)
        assert [row["SN"] for row in rows] == ["chr1", "chr2"]

        # Probe mode enforces max_index_bytes.
        with pytest.raises(ReferenceProbeLimit):
            read_dict_sequences(fasta, probe=ReferenceProbe(max_index_bytes=16))

        if sys.platform != "win32":
            # Outside-scope symlink .dict is refused.
            outside = tmp_path / "outside.dict"
            outside.write_text("@SQ\tSN:chr1\tLN:100\n", encoding="utf-8")
            dict_path.unlink()
            dict_path.symlink_to(outside)
            assert read_dict_sequences(fasta) == []

            # Non-regular FIFO .dict never blocks and returns [].
            dict_path.unlink()
            os.mkfifo(dict_path)
            assert read_dict_sequences(fasta) == []

            # Out-of-scope path must be refused without calling os.path.realpath.
            outside_fasta = tmp_path / "outside.fa.gz"
            outside_fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
            outside_fai = Path(f"{outside_fasta}.fai")
            outside_fai.write_text(
                f"chr1\t{_HG38_CHR1_LEN}\t7\t60\t61\n", encoding="utf-8"
            )
            assert read_fai_lengths(outside_fasta) == {}
            real_realpath = os.path.realpath

            def _forbid_outside_realpath(
                p: str | os.PathLike[str], *, strict: bool = False
            ) -> str:
                if os.fspath(p) == str(outside_fai):
                    raise AssertionError("realpath called on out-of-scope path")
                return real_realpath(p, strict=strict)

            monkeypatch.setattr(os.path, "realpath", _forbid_outside_realpath)
            with pytest.raises(OSError):
                with ref_assets._open_reference_metadata(outside_fai, None):
                    pass


def test_read_fai_lengths_honors_allow_online_only_without_relaxing_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Caller's explicit allow_online_only=True must reach the pinned opener for
    approved reads, while local_reads_only() preflight stays strictly fail-closed."""
    fasta = _write_indexed_fasta(
        tmp_path / "hs38DH.fa.gz",
        {"chr1": _HG38_CHR1_LEN},
        m5_fill="2",
    )
    fai = Path(f"{fasta}.fai")
    fai_stat = fai.stat()

    def _is_fai_offline(info: os.stat_result) -> bool:
        return info.st_dev == fai_stat.st_dev and info.st_ino == fai_stat.st_ino

    def _is_fai_offline_path(candidate: object) -> bool:
        return Path(str(candidate)).resolve() == fai.resolve()

    monkeypatch.setattr(ref_metadata_io, "is_cloud_offline", _is_fai_offline)
    monkeypatch.setattr(online_only, "is_cloud_offline_path", _is_fai_offline_path)
    monkeypatch.setattr(
        execution_context, "is_unapproved_online_only", _is_fai_offline_path
    )

    # Unapproved read refuses the online-only .fai.
    assert read_fai_lengths(fasta) == {}
    # Explicit caller approval succeeds through the pinned opener.
    assert read_fai_lengths(fasta, allow_online_only=True) == {"chr1": _HG38_CHR1_LEN}
    # Preflight (local_reads_only) is NEVER relaxed even with allow_online_only=True.
    with online_only.local_reads_only():
        assert read_fai_lengths(fasta, allow_online_only=True) == {}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 0o111 search-only dir")
def test_read_fai_and_dict_succeed_beneath_search_only_ancestor_dir(
    tmp_path: Path,
) -> None:
    """A readable .fai/.dict beneath a 0o111 (execute/search-only, no read bit)
    POSIX ancestor directory must still open via search-only ancestor handles."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses 0o111 directory mode")
    allowed = tmp_path / "allowed"
    search_only = allowed / "search_only"
    fasta = _write_indexed_fasta(
        search_only / "hs38DH.fa.gz",
        {"chr1": _HG38_CHR1_LEN},
        m5_fill="2",
    )
    os.chmod(search_only, 0o111)
    try:
        assert read_fai_lengths(fasta) == {"chr1": _HG38_CHR1_LEN}
        assert [row["SN"] for row in read_dict_sequences(fasta)] == ["chr1"]
        with read_scope.limited_to_folders([allowed]):
            assert read_fai_lengths(fasta) == {"chr1": _HG38_CHR1_LEN}
            assert [row["SN"] for row in read_dict_sequences(fasta)] == ["chr1"]
    finally:
        os.chmod(search_only, 0o755)


def test_2789_drops_wrong_build_default_when_md5_or_header_given_without_input_path(
    tmp_path: Path,
) -> None:
    """#2789: When ReferenceLibrary is given md5_sig or header (without input_path),
    a default fallback FASTA must not be treated as input build evidence and
    override the input's signature/header build."""
    root = tmp_path / "reflib"
    _write_indexed_fasta(
        root / "genomes" / "hs38.fa.gz",
        {"chr1": _HG38_CHR1_LEN, "chr2": _HG38_CHR2_LEN},
        m5_fill="2",
    )
    hs37_header = _sam_header({"1": _HG19_CHR1_LEN}, m5_fill="1")

    # Known hs37 MD5 signature with only hs38 installed must drop hs38.
    lib_by_md5 = ReferenceLibrary(
        root,
        "14b392c68a6a34d0083b360d734eb5f7",
        skip_full_search=True,
        verify_download=False,
        header=hs37_header,
    )
    assert lib_by_md5.build == "hg19"
    assert lib_by_md5.fasta is None

    # Unrecognized MD5 signature + hg19 header (without input_path) must also
    # detect hg19 from the header and drop hs38.
    lib_by_header = ReferenceLibrary(
        root,
        "deadbeef" * 4,
        skip_full_search=True,
        verify_download=False,
        header=hs37_header,
    )
    assert lib_by_header.build == "hg19"
    assert lib_by_header.fasta is None
