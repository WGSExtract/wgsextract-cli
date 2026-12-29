"""consensus apply: exact consensus sequences from real bcftools on tiny genomes."""

import gzip
import logging
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.consensus import apply as consensus
from wgsextract_cli.core import file_lock
from wgsextract_cli.core.atomic_output import atomic_output_mode, publication_lock
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()


def _bgzip_index(plain: Path, target: Path | None = None) -> str:
    if _pysam is not None:
        dest = target or Path(f"{plain}.gz")
        _pysam.tabix_compress(str(plain), str(dest), force=True)
        _pysam.tabix_index(str(dest), preset="vcf", force=True)
        return str(dest)
    return bgzip_index(plain, target)


def _faidx(ref: Path) -> None:
    if _pysam is not None:
        _pysam.faidx(str(ref))
    else:
        run_command(["samtools", "faidx", str(ref)])


def _vcf_body(vcf: str) -> str:
    if _pysam is not None:
        with _pysam.VariantFile(vcf) as vf:
            return "".join(str(rec) for rec in vf)
    return run_command(["bcftools", "view", "-H", vcf], capture_output=True).stdout


def _write_ref_with_fai(ref_path: Path, contigs: tuple[str, ...], seq: str) -> None:
    chunks: list[bytes] = []
    fai_lines: list[str] = []
    offset = 0
    seq_bytes = seq.encode()
    seq_len = len(seq_bytes)
    for contig in contigs:
        header_bytes = f">{contig}\n".encode()
        chunks.append(header_bytes)
        offset += len(header_bytes)
        fai_lines.append(f"{contig}\t{seq_len}\t{offset}\t{seq_len}\t{seq_len + 1}\n")
        chunks.append(seq_bytes + b"\n")
        offset += seq_len + 1
    ref_path.write_bytes(b"".join(chunks))
    Path(f"{ref_path}.fai").write_bytes("".join(fai_lines).encode("ascii"))


# 1-based position p holds "ACGT"[(p - 1) % 4]: T at 12 and 16, C at 10.
REF = "ACGT" * 50


def _vcf(
    path: Path, body: str, contigs=("chr1",), samples=("S",), *, header="", length=200
) -> str:
    text = (
        "##fileformat=VCFv4.2\n"
        + header
        + "".join(f"##contig=<ID={c},length={length}>\n" for c in contigs)
        + '##FILTER=<ID=FAIL,Description="f">\n'
        '##INFO=<Number=1,Type=Integer,Description="e",ID=END>\n'
        '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="s">\n'
        '##ALT=<ID=DEL,Description="d">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
        + "".join(f"\t{s}" for s in ("FORMAT", *samples) if samples)
        + "\n"
        + body
    )
    plain = path.with_suffix("")
    plain.write_text(text, encoding="utf-8")
    return _bgzip_index(plain, path)


def _to_fasta(
    tmp_path: Path,
    body: str,
    *argv: str,
    contigs=("chr1",),
    ref=None,
    header="",
    seq=REF,
    index_ref: bool = True,
):
    """Run `consensus apply` and return {header: sequence} of the consensus."""
    ref_path = tmp_path / "ref.fa"
    ref_contigs = tuple(ref or ("chr1",))
    if index_ref:
        _write_ref_with_fai(ref_path, ref_contigs, seq)
    else:
        ref_path.write_text(
            "".join(f">{c}\n{seq}\n" for c in ref_contigs), encoding="utf-8"
        )
    vcf = _vcf(tmp_path / "v.vcf.gz", body, contigs, header=header, length=len(seq))
    out = tmp_path / "out"
    fast_run_wgsextract(
        "consensus", "apply", "--input", vcf, "--ref", str(ref_path),
        "--outdir", str(out), *argv,
    )  # fmt: skip
    seqs: dict[str, str] = {}
    with gzip.open(out / "v_consensus.fa.gz", "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith(">"):
                name = line[1:].strip()
                seqs[name] = ""
            else:
                seqs[name] += line.strip()
    return seqs


@pytest.fixture(scope="module")
def _cached_prior_chain_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def build(root: Path) -> None:
        with pytest.MonkeyPatch.context() as mp:
            install_tool_version_cache(mp)
            _to_fasta(root, _rec(12, "TA", "T", "1/1"), "--chain")

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "vcf-consensus"),
        b"prior-chain-run-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools", "bcftools", "tabix"),
        names=(
            "ref.fa",
            "ref.fa.fai",
            "out",
        ),
        build=build,
    )


def _seed_prior_chain_run(cached: Path, dst: Path) -> None:
    shutil.copy2(cached / "ref.fa", dst / "ref.fa")
    shutil.copy2(cached / "ref.fa.fai", dst / "ref.fa.fai")
    out = dst / "out"
    out.mkdir(parents=True, exist_ok=True)
    for src in (cached / "out").iterdir():
        if src.is_file():
            shutil.copy2(src, out / src.name)


def _rec(pos, ref, alt, gt, flt="PASS", chrom="chr1", info="."):
    return f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\t{flt}\t{info}\tGT\t{gt}\n"


def _with(pos: int, bases: str, drop: int = 1, seq: str = REF) -> str:
    """``seq`` with ``drop`` bases at 1-based ``pos`` replaced by ``bases``."""
    return seq[: pos - 1] + bases + seq[pos - 1 + drop :]


def test_multiallelic_het_becomes_two_alt_iupac_code(tmp_path):
    seqs = _to_fasta(tmp_path, _rec(12, "T", "C,G", "1/2"), index_ref=False)
    assert seqs == {"chr1": _with(12, "S")}


def test_homozygous_indels_shift_sequence_and_chain(tmp_path):
    body = _rec(12, "TA", "T", "1/1") + _rec(20, "T", "TGG", "1/1")
    seqs = _to_fasta(tmp_path, body, "--chain")
    assert seqs == {"chr1": _with(12, "T", 2, seq=_with(20, "TGG"))}
    chain = (
        (tmp_path / "out" / "v_consensus.chain").read_text(encoding="utf-8").split("\n")
    )
    # Reference 200 bp -> consensus 201 bp: 12 bp, 1 deleted, 7 bp, 2 inserted.
    assert chain[0].split()[2:] == "chr1 200 + 0 200 chr1 201 + 0 201 1".split()
    assert chain[1:4] == ["12 1 0", "7 0 2", "180"]


@pytest.mark.parametrize(
    ("haplotype", "expected"),
    [
        ("1", _with(12, "C")),  # 1|0 applies; 0|1 and unphased 0/1 keep REF
        ("2", _with(20, "C", seq=_with(16, "G"))),
        ("alt", _with(20, "C", seq=_with(16, "G", seq=_with(12, "C")))),
        ("iupac", _with(20, "Y", seq=_with(16, "K", seq=_with(12, "Y")))),
    ],
)
def test_haplotype_choice_picks_alleles(tmp_path, haplotype, expected):
    body = (
        _rec(12, "T", "C", "1|0")
        + _rec(16, "T", "G", "0|1")
        + _rec(20, "T", "C", "0/1")
    )
    assert _to_fasta(tmp_path, body, "--haplotype", haplotype) == {"chr1": expected}


def test_uncalled_n_keeps_only_called_reference_and_masks_no_calls(tmp_path):
    body = _rec(12, "T", "C", "0/0") + _rec(16, "T", "G", "./.")
    seqs = _to_fasta(tmp_path, body, "--uncalled", "n", "--region", "chr1:1-20")
    assert seqs == {"chr1:1-20": "N" * 11 + "T" + "N" * 8}


@pytest.mark.parametrize(
    "header",
    [
        "##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)\n",
        "##wgseReferenceEvidence=<Engine=bcftools,Version=1.23,QualityModel=depth>\n",
    ],
    ids=["gatk-band", "published-evidence"],
)
def test_1222_declared_gvcf_with_single_base_calls_masks_gaps(tmp_path, header):
    body = _rec(2, "C", ".", "0/0") + _rec(4, "T", ".", "0/0")
    seqs = _to_fasta(
        tmp_path, body, "--uncalled", "auto", "--region", "chr1:1-5", header=header
    )
    assert seqs == {"chr1:1-5": "NCNTN"}


@pytest.mark.parametrize(
    ("alt_suffix", "block_alt", "header"),
    [
        (
            ",<NON_REF>",
            "<NON_REF>",
            '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n',
        ),
        ("", ".", ""),
    ],
    ids=["non-ref-no-bands", "block-with-reordered-end-header"],
)
def test_1899_late_gvcf_block_masks_uncovered_consensus_bases(
    tmp_path, alt_suffix, block_alt, header
):
    ref = REF * 53
    body = "".join(
        _rec(pos, base, ("C" if base == "A" else "A") + alt_suffix, "1/1")
        for pos, base in enumerate(ref[:10_500], 1)
    )
    body += _rec(10_502, "C", block_alt, "0/0", info="END=10504")
    seqs = _to_fasta(
        tmp_path,
        body,
        "--uncalled",
        "auto",
        "--region",
        "chr1:10500-10506",
        header=header,
        seq=ref,
    )
    assert seqs == {"chr1:10500-10506": "ANCGTNN"}


def test_gvcf_no_call_block_is_masked_whole(tmp_path):
    body = _rec(1, "A", "<*>", "./.", ".", info="END=50") + _rec(
        51, "G", "<*>", "0/0", ".", info="END=200"
    )
    seqs = _to_fasta(tmp_path, body, "--region", "chr1:1-60")
    assert seqs == {"chr1:1-60": "N" * 50 + REF[50:60]}


def test_failed_gvcf_call_is_masked_unless_filtered_calls_are_included(tmp_path):
    body = (
        _rec(1, "A", "<*>", "0/0", ".", info="END=10")
        + _rec(11, "G", "A", "1/1", "FAIL")
        + _rec(12, "T", "<*>", "0/0", ".", info="END=200")
    )
    seqs = _to_fasta(tmp_path, body, "--region", "chr1:1-20")
    assert seqs == {"chr1:1-20": _with(11, "N")[:20]}
    seqs = _to_fasta(tmp_path, body, "--region", "chr1:1-20", "--include-filtered")
    assert seqs == {"chr1:1-20": _with(11, "A")[:20]}


@pytest.mark.parametrize("region", [None, "chr1:1-40"])
def test_user_mask_and_gvcf_uncalled_mask_both_apply(tmp_path, region):
    (tmp_path / "m.bed").write_text("chr1\t20\t30\n", encoding="utf-8")
    body = _rec(1, "A", "<*>", "0/0", ".", info="END=180") + _rec(192, "T", "C", "1/1")
    argv = ["--mask", str(tmp_path / "m.bed")] + (
        ["--region", region] if region else []
    )
    seqs = _to_fasta(tmp_path, body, *argv)
    whole = REF[:20] + "N" * 10 + REF[30:180] + "N" * 11 + "C" + "N" * 8
    assert seqs == ({"chr1": whole} if not region else {region: whole[:40]})


def test_vcf_contigs_are_renamed_to_reference_naming(tmp_path):
    body = _rec(12, "T", "C", "1/1", chrom="MT")
    seqs = _to_fasta(tmp_path, body, contigs=("MT",), ref=("chr1", "chrM"))
    assert seqs == {"chr1": REF, "chrM": _with(12, "C")}
    seqs = _to_fasta(
        tmp_path, body, "--region", "MT:1-20", contigs=("MT",), ref=("chr1", "chrM")
    )
    assert seqs == {"chrM:1-20": _with(12, "C")[:20]}


@pytest.mark.parametrize(
    ("chrom", "pos", "alt"), [("chrM", 12, "C"), ("chrMT", 16, "G")]
)
def test_1925_consensus_selects_the_source_in_its_rename_plan(
    tmp_path, chrom, pos, alt
):
    body = _rec(12, "T", "C", "1/1", chrom="M") + _rec(16, "T", "G", "1/1", chrom="MT")
    sequence = _to_fasta(
        tmp_path,
        body,
        "--region",
        f"{chrom}:1-20",
        contigs=("M", "MT"),
        ref=("chrM", "chrMT"),
    )
    assert sequence == {f"{chrom}:1-20": _with(pos, alt)[:20]}


def test_1925_consensus_does_not_rename_an_unused_header_alias(tmp_path):
    body = _rec(12, "T", "C", "1/1", chrom="chrM")
    sequence = _to_fasta(tmp_path, body, contigs=("chrM", "MT"), ref=("chrM",))
    assert sequence == {"chrM": _with(12, "C")}


def test_vcf_contigs_missing_from_reference_are_skipped(tmp_path, caplog):
    body = _rec(12, "T", "C", "1/1") + _rec(12, "T", "C", "1/1", chrom="HLA-A*01:01")
    with caplog.at_level(logging.WARNING):
        seqs = _to_fasta(tmp_path, body, contigs=("chr1", "HLA-A*01:01"))
    assert seqs == {"chr1": _with(12, "C")}
    assert "HLA-A*01:01" in caplog.text


def test_vcf_without_reference_contigs_is_rejected(tmp_path):
    with pytest.raises(WGSExtractError, match="different reference|contigs"):
        _to_fasta(tmp_path, _rec(12, "T", "C", "1/1", chrom="chrZ"), contigs=("chrZ",))


def test_issue_1243_bgz_named_vcf_still_has_its_contig_lengths_checked(tmp_path):
    # Narrowing VCF names to .vcf.bgz sent sample.bgz headers to samtools.
    ref = tmp_path / "ref.fa"
    _write_ref_with_fai(ref, ("chr1",), REF)
    vcf = _vcf(tmp_path / "v.bgz", _rec(12, "T", "C", "1/1"), length=300)
    with pytest.raises(WGSExtractError, match="different reference"):
        fast_run_wgsextract(
            "consensus", "apply", "--input", vcf, "--ref", str(ref),
            "--outdir", str(tmp_path / "out"),
        )  # fmt: skip


def test_region_outside_vcf_is_reference_and_unknown_contig_fails(tmp_path):
    seqs = _to_fasta(
        tmp_path, _rec(12, "T", "C", "1/1"), "--region", "chr2:1-20",
        ref=("chr1", "chr2"),
    )  # fmt: skip
    assert seqs == {"chr2:1-20": REF[:20]}
    with pytest.raises(WGSExtractError, match="'chr9' is not in the reference"):
        _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--region", "chr9:1-20")


def test_unknown_sample_and_sites_only_vcf_are_rejected(tmp_path):
    with pytest.raises(WGSExtractError, match="no sample named 'X'"):
        _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--sample", "X")
    ref = tmp_path / "ref.fa"
    vcf = _vcf(tmp_path / "s.vcf.gz", "chr1\t12\t.\tT\tC\t50\tPASS\t.\n", samples=())
    with pytest.raises(WGSExtractError, match="no samples"):
        fast_run_wgsextract("consensus", "apply", "--input", vcf, "--ref", str(ref))


def test_missing_reference_fails_before_writing(tmp_path):
    vcf = _vcf(tmp_path / "v.vcf.gz", _rec(12, "T", "C", "1/1"))
    with pytest.raises(WGSExtractError, match="consensus generation"):
        fast_run_wgsextract(
            "consensus", "apply", "--input", vcf, "--outdir", str(tmp_path)
        )
    assert not list(tmp_path.glob("*consensus*"))


def _consensus_outputs(out: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in out.iterdir()}


@pytest.mark.parametrize("previous_result", [False, True], ids=["first-run", "retry"])
def test_1236_ref_mismatch_leaves_consensus_outputs_untouched(
    tmp_path, previous_result
):
    out = tmp_path / "out"
    with atomic_output_mode(True):
        if previous_result:
            assert _to_fasta(tmp_path, _rec(12, "TA", "T", "1/1"), "--chain") == {
                "chr1": _with(12, "T", 2)
            }
            names = (
                "v_consensus.fa.gz",
                "v_consensus.fa.gz.fai",
                "v_consensus.fa.gz.gzi",
                "v_consensus.chain",
            )
            expected = {name: (out / name).read_bytes() for name in names}
        else:
            expected = {}
        with pytest.raises(WGSExtractError, match="does not match the REF allele"):
            _to_fasta(tmp_path, _rec(12, "A", "C", "1/1"), "--chain")

    assert _consensus_outputs(out) == expected


def test_1236_failed_faidx_retry_preserves_consensus(
    tmp_path, monkeypatch, _cached_prior_chain_run
):
    require_bare_name_fakes()
    out = tmp_path / "out"
    _seed_prior_chain_run(_cached_prior_chain_run, tmp_path)
    previous = _consensus_outputs(out)
    samtools = get_tool_path("samtools")
    bindir = tmp_path / "bin"
    python_tool(
        bindir,
        "samtools",
        "import os, sys\n"
        "if sys.argv[1] == 'faidx' and sys.argv[2].endswith('.fa.gz'):\n"
        "    sys.exit('cannot index consensus output')\n"
        f"os.execv({samtools!r}, [{samtools!r}, *sys.argv[1:]])\n",
    )
    with monkeypatch.context() as env:
        env.setenv("PATH", str(bindir), prepend=os.pathsep)
        clear_tool_caches()
        try:
            with pytest.raises(WGSExtractError, match="cannot index consensus output"):
                _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--chain")
        finally:
            clear_tool_caches()
    assert _consensus_outputs(out) == previous


@pytest.mark.parametrize("publishing", [False, True], ids=["retiring", "publishing"])
def test_1236_interrupt_after_rename_restores_prior_consensus(
    tmp_path, monkeypatch, _cached_prior_chain_run, publishing
):
    out = tmp_path / "out"
    _seed_prior_chain_run(_cached_prior_chain_run, tmp_path)
    previous = _consensus_outputs(out)
    replace = Path.replace
    interrupted = False

    def interrupted_replace(source, target):
        nonlocal interrupted
        result = replace(source, target)
        matches = (
            target == out / "v_consensus.fa.gz.gzi"
            if publishing
            else source == out / "v_consensus.fa.gz"
        )
        if matches and not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(Path, "replace", interrupted_replace)
    with pytest.raises(KeyboardInterrupt):
        _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--chain")

    assert _consensus_outputs(out) == previous


def test_1236_blocked_index_destination_leaves_no_partial_consensus(tmp_path):
    out = tmp_path / "out"
    blocked = out / "v_consensus.fa.gz.gzi"
    blocked.mkdir(parents=True)

    with pytest.raises(WGSExtractError, match=blocked.name):
        _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--chain")

    assert [
        path for path in out.iterdir() if not path.match(".wgse_publish-*.guard")
    ] == [blocked]
    assert blocked.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_1236_successful_retry_keeps_private_consensus_permissions(
    tmp_path, _cached_prior_chain_run
):
    _seed_prior_chain_run(_cached_prior_chain_run, tmp_path)
    fasta = tmp_path / "out" / "v_consensus.fa.gz"
    fasta.chmod(0o600)

    assert _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--chain") == {
        "chr1": _with(12, "C")
    }
    assert fasta.stat().st_mode & 0o777 == 0o600


def test_1236_cancelled_api_retry_waiting_to_publish_preserves_outputs(
    tmp_path, monkeypatch, _cached_prior_chain_run
):
    out = tmp_path / "out"
    ref = tmp_path / "ref.fa"
    vcf = tmp_path / "v.vcf.gz"
    _seed_prior_chain_run(_cached_prior_chain_run, tmp_path)
    expected = _consensus_outputs(out)
    _vcf(vcf, _rec(12, "T", "C", "1/1"))
    params = api.ConsensusApplyParams(
        input=vcf, ref=ref, outdir=out, chain=True, threads=1
    )
    cancel = api.CancelToken()
    exclusive_lock = file_lock.exclusive_lock

    def cancel_during_lock_wait(path, *args, checkpoint=None, **kwargs):
        if path != lock_path or checkpoint is None:
            return exclusive_lock(path, *args, checkpoint=checkpoint, **kwargs)
        first_attempt = True

        def checkpoint_retry():
            nonlocal first_attempt
            # #1348: the held guard forces a retry, independent of indexing speed.
            if not first_attempt:
                cancel.cancel()
            first_attempt = False
            checkpoint()

        return exclusive_lock(path, *args, checkpoint=checkpoint_retry, **kwargs)

    with publication_lock(out / "v_consensus.fa.gz"):
        lock_path = next(out.glob(".wgse_publish-*.guard")).with_suffix("")
        monkeypatch.setattr(file_lock, "exclusive_lock", cancel_during_lock_wait)
        assert (
            api.consensus.apply(params, cancel=cancel, check=False).status
            == "cancelled"
        )

    assert _consensus_outputs(out) == expected


def test_1222_structural_variant_end_does_not_mask_uncovered_bases(tmp_path):
    sv = _rec(12, "T", "<DEL>", "1/1", info="SVTYPE=DEL;END=40")
    assert _to_fasta(tmp_path, sv, "--uncalled", "auto") == {
        "chr1": REF[:12] + REF[40:]
    }


def test_1899_variant_with_undeclared_non_ref_alt_masks_gaps(tmp_path):
    body = _rec(1, "A", "<NON_REF>,C", "0/2")
    assert _to_fasta(tmp_path, body, "--uncalled", "auto") == {"chr1": "M" + "N" * 199}


def test_1899_info_key_ending_in_end_does_not_make_reference_block(tmp_path):
    body = _rec(1, "A", ".", "0/0", info="SVEND=10")
    header = '##INFO=<ID=SVEND,Number=1,Type=Integer,Description="Another end tag">\n'
    assert _to_fasta(tmp_path, body, "--uncalled", "auto", header=header) == {
        "chr1": REF
    }


def test_1899_bcftools_variant_only_alt_declaration_does_not_mask_gaps(tmp_path):
    header = '##ALT=<ID=*,Description="Represents allele(s) other than observed.">\n'
    body = _rec(12, "T", "C", "1/1")
    assert _to_fasta(tmp_path, body, "--uncalled", "auto", header=header) == {
        "chr1": _with(12, "C")
    }


def test_uncalled_mask_lists_gaps_between_overlapping_records(tmp_path):
    body = (
        _rec(5, "A", "<*>", "0/0", info="END=10")
        + _rec(8, "TACG", "T", "1/1")  # deletion covers 8-11
        + _rec(20, "T", "C", "1/1", "FAIL")
    )
    vcf = _vcf(tmp_path / "v.vcf.gz", body, contigs=("chr1", "chr2"))
    lengths = {"chr1": 30, "chr2": 7}
    bed = tmp_path / "u.bed"
    consensus.write_uncalled_mask(vcf, lengths, str(bed))
    assert bed.read_text(encoding="utf-8").splitlines() == [
        "chr1\t0\t4", "chr1\t11\t19", "chr1\t20\t30", "chr2\t0\t7",
    ]  # fmt: skip
    consensus.write_uncalled_mask(vcf, lengths, str(bed), "chr1:3-25", 'FILTER="PASS"')
    assert bed.read_text(encoding="utf-8").splitlines() == [
        "chr1\t2\t4",
        "chr1\t11\t25",
    ]
    with pytest.raises(WGSExtractError, match="Listing called positions failed"):
        consensus.write_uncalled_mask(str(tmp_path / "none.vcf.gz"), lengths, str(bed))


def test_regional_mask_queries_only_overlapping_records(tmp_path, monkeypatch):
    from types import SimpleNamespace

    body = (
        _rec(5, "A", "<*>", "0/0", info="END=10")
        + _rec(8, "TACG", "T", "1/1")
        + _rec(20, "T", "C", "1/1", "FAIL")
        + _rec(100, "T", "C", "1/1")
        + _rec(12, "T", "C", "1/1", chrom="chr2")
    )
    vcf = _vcf(tmp_path / "v.vcf.gz", body, contigs=("chr1", "chr2"))
    observed = []
    real_popen = consensus.popen

    def capture(*args, **kwargs):
        process = real_popen(*args, **kwargs)

        def lines():
            with process.stdout as source:
                for line in source:
                    observed.append(line)
                    yield line

        return SimpleNamespace(stdout=lines(), wait=process.wait)

    monkeypatch.setattr(consensus, "popen", capture)
    bed = tmp_path / "regional.bed"
    consensus.write_uncalled_mask(
        vcf, {"chr1": 200, "chr2": 200}, str(bed), "chr1:8-25", 'FILTER="PASS"'
    )
    assert bed.read_text(encoding="utf-8") == "chr1\t11\t25\n"
    assert observed == ["chr1\t4\t10\n", "chr1\t7\t11\n"]


@pytest.mark.parametrize(
    ("record_ref", "alt", "fasta", "expected"),
    [
        ("N", "NTT", "R", ("R", "RTT")),
        ("NC", "A,NG", "RC", ("RC", "A,RG")),
        ("A", "G", "R", ("R", "G")),
        ("C", "CTT", "Y", ("Y", "CTT")),  # keep the called concrete ALT
        ("CAT", "C", "YRT", ("YRT", "C")),
        ("C", "G", "R", None),  # an incompatible base is left to fail
        ("N", "G", "RC", None),  # lengths differ
        ("R", "G", "R", None),  # already matches
    ],
)
def test_fixed_ref_record_resolves_compatible_ambiguities(
    record_ref, alt, fasta, expected
):
    line = f"chr1\t9\t.\t{record_ref}\t{alt}\t50\tPASS\t.\n"
    fixed = consensus._fixed_ref_record(line, fasta)
    assert (fixed and tuple(fixed.split("\t")[3:5])) == expected


def test_compatible_indel_lookup_crosses_batch_boundary(tmp_path):
    count = 2050
    sequence = "ACGT" * (count + 1)
    sequence = sequence[:8193] + "Y" + sequence[8194:]
    ref = tmp_path / "ref.fa"
    ref.write_text(f">chr1\n{sequence}\n", encoding="utf-8")
    _faidx(ref)
    plain = tmp_path / "many.vcf"
    original = "".join(_rec(4 * i + 1, "AC", "A", "1/1") for i in range(count))
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={len(sequence)}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n" + original,
        encoding="utf-8",
    )
    vcf = _bgzip_index(plain, tmp_path / "many.vcf.gz")
    work = tmp_path / "work"
    work.mkdir()
    prepared = consensus._match_ambiguous_ref_bases(vcf, str(ref), "1", str(work))
    body = _vcf_body(prepared)
    expected = original.replace("\t8193\t.\tAC\tA\t", "\t8193\t.\tAY\tA\t")
    assert body == expected
    assert _vcf_body(vcf) == original


def test_region_with_thousands_separators_applies_variants(tmp_path):
    seq = REF * 10
    seqs = _to_fasta(
        tmp_path, _rec(12, "T", "C", "1/1"), "--region", "chr1:1-1,500", seq=seq
    )
    assert list(seqs.values()) == [_with(12, "C", seq=seq)[:1500]]


@pytest.mark.parametrize(
    ("region", "expected"), [("chr1:12", "C"), ("chr1:12-", "C" + REF[12:])]
)
def test_1895_consensus_distinguishes_one_base_and_open_end(tmp_path, region, expected):
    seqs = _to_fasta(tmp_path, _rec(12, "T", "C", "1/1"), "--region", region)
    assert list(seqs.values()) == [expected]


def test_iupac_keeps_reference_at_heterozygous_deletion(tmp_path):
    seqs = _to_fasta(tmp_path, _rec(12, "TA", "T", "0/1"))
    assert seqs == {"chr1": REF}


def test_2642_match_ambiguous_uses_fai_and_preserves_colocated_records(
    tmp_path, monkeypatch
):
    seq = "ACGT" * 20
    seq = seq[:13] + "Y" + seq[14:]  # 1-based pos 14 is Y (matches C)
    ref = tmp_path / "ref.fa"
    ref.write_text(f">chr1\n{seq}\n", encoding="utf-8")
    _faidx(ref)
    body = (
        _rec(13, "AC", "A", "1/1")
        + _rec(13, "A", "G", "0/1")  # co-located non-indel at same POS
        + _rec(21, "AC", "A", "1/1")
    )
    vcf = _vcf(tmp_path / "colocated.vcf.gz", body, length=len(seq))
    work = tmp_path / "work"
    work.mkdir()
    faidx_calls: list[list[str]] = []
    real_run = consensus.run_command

    def spy_run(cmd, *args, **kwargs):
        if cmd and str(cmd[0]) == "samtools" and len(cmd) > 1 and cmd[1] == "faidx":
            faidx_calls.append([str(c) for c in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(consensus, "run_command", spy_run)
    prepared = consensus._match_ambiguous_ref_bases(vcf, str(ref), "4", str(work))
    result = _vcf_body(prepared)
    assert faidx_calls == []
    assert result == (
        _rec(13, "AY", "A", "1/1")
        + _rec(13, "A", "G", "0/1")
        + _rec(21, "AC", "A", "1/1")
    )


def test_2642_match_ambiguous_preserves_records_with_stale_index(tmp_path):
    seq = "ACGT" * 20
    seq = seq[:13] + "Y" + seq[14:]  # 1-based pos 14 is Y (matches C)
    ref = tmp_path / "ref.fa"
    ref.write_text(f">chr1\n{seq}\n", encoding="utf-8")
    _faidx(ref)

    # Build a stale index from a version missing the pos-13 records.
    stale_source = _vcf(
        tmp_path / "stale_source.vcf.gz", _rec(21, "AC", "A", "1/1"), length=len(seq)
    )
    full_body = (
        _rec(13, "AC", "A", "1/1")
        + _rec(13, "A", "G", "0/1")
        + _rec(21, "AC", "A", "1/1")
    )
    vcf = _vcf(tmp_path / "target.vcf.gz", full_body, length=len(seq))
    stale_tbi = Path(f"{vcf}.tbi")
    shutil.copyfile(f"{stale_source}.tbi", stale_tbi)
    # Even a newer mtime on the stale index must not cause records to be dropped.
    newer = Path(vcf).stat().st_mtime + 60
    os.utime(stale_tbi, (newer, newer))

    work = tmp_path / "work"
    work.mkdir()
    prepared = consensus._match_ambiguous_ref_bases(vcf, str(ref), "4", str(work))
    result = _vcf_body(prepared)
    assert result == (
        _rec(13, "AY", "A", "1/1")
        + _rec(13, "A", "G", "0/1")
        + _rec(21, "AC", "A", "1/1")
    )


def test_uncalled_mask_reaps_query_on_stream_error(tmp_path, monkeypatch):
    import subprocess
    import sys

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; print('malformed', flush=True); time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    monkeypatch.setattr(consensus, "popen", lambda *args, **kwargs: proc)
    try:
        with pytest.raises(ValueError):
            consensus.write_uncalled_mask(
                "input.vcf", {"chr1": 20}, str(tmp_path / "mask.bed")
            )
        assert proc.poll() is not None, "query process was not reaped"
        assert proc.stdout.closed
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
