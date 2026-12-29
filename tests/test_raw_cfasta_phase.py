"""Tests for Stage 7 of #2324: ``wgsextract consensus phase`` (trio/duo Mendelian phasing)."""

from __future__ import annotations

import gzip
import os
import shutil
import subprocess
import sys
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
from tests.vcf_pipeline_helpers import fast_bgzip_bytes
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.atomic_output import output_publication_scope, publication_lock
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.raw.cfasta_phase import phase_cfasta_trio
from wgsextract_cli.core.raw.consensus_codes import CONSENSUS_FASTA_FORMAT_VERSION
from wgsextract_cli.core.raw.reader import ConsensusFastaReader

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_FAIDX_LOCK = threading.Lock()

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _install_fast_samtools_faidx(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    """Serve exact ``samtools faidx`` indexing calls in-process via pysam."""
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

    def _parse_faidx_args(cmd: Sequence[Any]) -> tuple[str, list[str]] | None:
        if len(cmd) == 3 and cmd[1] == "faidx":
            target_arg = cmd[2]
            if isinstance(target_arg, (str, os.PathLike)):
                target = str(target_arg)
                if target and not target.startswith("-"):
                    return target, [target]
            return None
        if len(cmd) == 5 and cmd[1] == "faidx" and cmd[2] == "--fai-idx":
            fai_arg, target_arg = cmd[3], cmd[4]
            if isinstance(fai_arg, (str, os.PathLike)) and isinstance(
                target_arg, (str, os.PathLike)
            ):
                fai, target = str(fai_arg), str(target_arg)
                if (
                    fai
                    and target
                    and not fai.startswith("-")
                    and not target.startswith("-")
                ):
                    return target, ["--fai-idx", fai, target]
            return None
        if (
            len(cmd) == 7
            and cmd[1] == "faidx"
            and cmd[2] == "--fai-idx"
            and cmd[4] == "--gzi-idx"
        ):
            fai_arg, gzi_arg, target_arg = cmd[3], cmd[5], cmd[6]
            if (
                isinstance(fai_arg, (str, os.PathLike))
                and isinstance(gzi_arg, (str, os.PathLike))
                and isinstance(target_arg, (str, os.PathLike))
            ):
                fai, gzi, target = str(fai_arg), str(gzi_arg), str(target_arg)
                if (
                    fai
                    and gzi
                    and target
                    and not fai.startswith("-")
                    and not gzi.startswith("-")
                    and not target.startswith("-")
                ):
                    return target, ["--fai-idx", fai, "--gzi-idx", gzi, target]
            return None
        return None

    def _spawn(
        self: Any,
        name: str,
        cmd: Any,
        *,
        factory: Any = subprocess.Popen,
        **kwargs: Any,
    ) -> Any:
        if (
            factory is subprocess.Popen
            and isinstance(cmd, Sequence)
            and not isinstance(cmd, (str, bytes))
            and len(cmd) in (3, 5, 7)
            and isinstance(cmd[0], str)
        ):
            exe = cmd[0]
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            compatible_stdin = stdin in (None, subprocess.DEVNULL)
            parsed = _parse_faidx_args(cmd)
            if (
                parsed is not None
                and same_cwd
                and compatible_stdin
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                target, faidx_args = parsed
                path_env = env["PATH"]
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
                if matches and Path(target).is_file():
                    with _PYSAM_FAIDX_LOCK:
                        try:
                            _pysam.faidx(*faidx_args)
                        except (_pysam.SamtoolsError, OSError, ValueError):
                            return prev_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                    text_mode = bool(
                        kwargs.get("text")
                        or kwargs.get("universal_newlines")
                        or kwargs.get("encoding") is not None
                    )
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        "",
                        text=text_mode,
                        fallback_stream=sys.stdout,
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"),
                        "",
                        text=text_mode,
                        fallback_stream=sys.stderr,
                    )
                    return _CompletedProcess(
                        [str(item) for item in cmd],
                        0,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_raw_phase_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_samtools_faidx(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


def _write_cfa(
    path: Path,
    contigs: dict[str, str],
    *,
    sample: str,
    reference: str = "GRCh38",
    insertions: list[tuple[str, int, str]] | None = None,
    compress: bool = True,
) -> Path:
    plain = path.with_suffix("") if compress and path.name.endswith(".gz") else path
    with plain.open("w", encoding="utf-8", newline="\n") as fh:
        for idx, (name, seq) in enumerate(contigs.items()):
            tags = [f"[LN={len(seq)}]"]
            if idx == 0:
                tags = [
                    f"[format={CONSENSUS_FASTA_FORMAT_VERSION}]",
                    "[assembly_type=diploid]",
                    f"[name={sample}]",
                    f"[reference={reference}]",
                    *tags,
                ]
            fh.write(f">{name} {' '.join(tags)}\n")
            for start in range(0, len(seq), 80):
                fh.write(seq[start : start + 80] + "\n")
        for chrom, pos1, ins_seq in insertions or ():
            fh.write(
                f">{chrom}_{pos1} [anchor={chrom}:{pos1}] [LN={len(ins_seq)}]\n{ins_seq}\n"
            )
    if compress:
        fast_bgzip_bytes(path, plain.read_bytes())
        plain.unlink()
        build_fasta_indexes(path)
        return path
    build_fasta_indexes(plain)
    return plain


def _read_hfna(path: Path) -> dict[str, str]:
    opener = gzip.open if path.name.endswith(".gz") else open
    seqs: dict[str, list[str]] = {}
    cur: str | None = None
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith(">"):
                cur = line[1:].strip().split()[0]
                seqs[cur] = []
            elif cur is not None:
                seqs[cur].append(line.strip())
    return {k: "".join(v) for k, v in seqs.items()}


def test_raw_phase_full_trio_autosome_indels_and_sex_chromosomes(tmp_path: Path):
    """Full trio phases SNVs, het deletions, het insertions, chrM, chrY, and male chrX."""
    # chr1 length 20:
    # pos 1: hom A (M=A, F=A) -> mat=A, pat=A
    # pos 2: het R (A/G), M=A/A, F=G/G -> mat=A, pat=G (phased)
    # pos 3: het Y (C/T), M=T/T, F=C/T -> mat=T, pat=C (phased)
    # pos 4: het S (C/G), M=S, F=S -> double-het unphased (keeps 'S' in iupac mode)
    # pos 5: het B (-/A), M=A/A, F=-/- -> mat=A, pat=- (phased het deletion!)
    # pos 6: hom A, M=G/G, F=A/A -> Mendelian violation (mat=A, pat=A, viol+=1)
    # pos 7: unread N -> mat=N, pat=N
    # pos 8: lowercase 'a' het insertion (mat has TT, pat has none) -> mat='a'+chr1_8='TT', pat='A'
    # pos 9: lowercase 'c' hom insertion (both parents have GG) -> both 'c'+chr1_9='GG'
    # pos 10..20: hom A
    mom_c1 = list("A" * 20)
    dad_c1 = list("A" * 20)
    kid_c1 = list("A" * 20)

    mom_c1[1], dad_c1[1], kid_c1[1] = "A", "G", "R"
    mom_c1[2], dad_c1[2], kid_c1[2] = "T", "Y", "Y"
    mom_c1[3], dad_c1[3], kid_c1[3] = "S", "S", "S"
    mom_c1[4], dad_c1[4], kid_c1[4] = "A", "-", "B"
    mom_c1[5], dad_c1[5], kid_c1[5] = "G", "A", "A"
    kid_c1[6] = "N"
    mom_c1[7], dad_c1[7], kid_c1[7] = "a", "A", "a"
    mom_c1[8], dad_c1[8], kid_c1[8] = "c", "c", "c"

    # Sex chromosomes + mtDNA (proband is Male because chrY has 100% called bases):
    # chrX (length 40 -> nonpar is None so entire chrX treated as maternal_only for male!)
    # chrY (length 40 -> paternal_only: mat='N'*40, pat=kid_y)
    # chrM (length 40 -> maternal_only: mat=kid_mt, pat='N'*40)
    mom = _write_cfa(
        tmp_path / "mom.cfa.gz",
        {"chr1": "".join(mom_c1), "chrX": "C" * 40, "chrY": "N" * 40, "chrM": "T" * 40},
        sample="MOM",
        insertions=[("chr1", 8, "TT"), ("chr1", 9, "GG")],
    )
    dad = _write_cfa(
        tmp_path / "dad.cfa.gz",
        {"chr1": "".join(dad_c1), "chrX": "G" * 40, "chrY": "G" * 40, "chrM": "A" * 40},
        sample="DAD",
        insertions=[("chr1", 9, "GG")],
    )
    # Child has het insertion at chr1:8 encoded with BDHV code 'VV' (het 'TT' vs '')
    # and hom insertion at chr1:9 ('GG').
    kid = _write_cfa(
        tmp_path / "kid.cfa.gz",
        {"chr1": "".join(kid_c1), "chrX": "C" * 40, "chrY": "G" * 40, "chrM": "T" * 40},
        sample="KID",
        insertions=[("chr1", 8, "VV"), ("chr1", 9, "GG")],
    )

    res = api.consensus.phase(
        api.ConsensusPhaseParams(
            input=kid,
            mother=mom,
            father=dad,
            outdir=tmp_path / "out",
        )
    )
    assert res.metrics["het_total"] == 4
    assert res.metrics["het_phased"] == 3
    assert res.metrics["het_unphased"] == 1
    assert res.metrics["mendelian_violations"] == 1
    assert res.metrics["ins_phased"] == 1

    mat_path = tmp_path / "out/kid_maternal.cfa.gz"
    pat_path = tmp_path / "out/kid_paternal.cfa.gz"
    assert (
        mat_path.is_file()
        and Path(f"{mat_path}.fai").is_file()
        and Path(f"{mat_path}.gzi").is_file()
    )
    assert (
        pat_path.is_file()
        and Path(f"{pat_path}.fai").is_file()
        and Path(f"{pat_path}.gzi").is_file()
    )
    assert (tmp_path / "out/kid_phase.tsv").is_file()
    assert (tmp_path / "out/kid_phase.html").is_file()

    mat_seqs = _read_hfna(mat_path)
    pat_seqs = _read_hfna(pat_path)

    # Verify phased chr1 bases
    assert mat_seqs["chr1"][:9] == "AATSAANac"
    assert pat_seqs["chr1"][:9] == "AGCS-ANA" + "c"
    # Verify phased insertion contigs: maternal has chr1_8='TT' and chr1_9='GG', paternal has ONLY chr1_9='GG'!
    assert mat_seqs["chr1_8"] == "TT"
    assert "chr1_8" not in pat_seqs
    assert mat_seqs["chr1_9"] == "GG"
    assert pat_seqs["chr1_9"] == "GG"

    # Verify sex & mtDNA uniparental inheritance (male proband -> chrX maternal, chrY paternal, chrM maternal)
    assert mat_seqs["chrX"] == "C" * 40 and pat_seqs["chrX"] == "N" * 40
    assert mat_seqs["chrY"] == "N" * 40 and pat_seqs["chrY"] == "G" * 40
    assert mat_seqs["chrM"] == "T" * 40 and pat_seqs["chrM"] == "N" * 40

    # Verify haploid metadata headers via ConsensusFastaReader
    with ConsensusFastaReader(mat_path) as r:
        assert r.metadata["assembly_type"] == "haploid"
        assert r.metadata["haplotype"] == "maternal"
        assert r.metadata["proband"] == "KID"
        assert r.metadata["mother"] == "MOM"
        assert r.metadata["father"] == "DAD"


def test_phase_uses_same_y_sample_before_and_after_indexing(tmp_path: Path) -> None:
    kid = tmp_path / "kid.cfa"
    kid.write_text(
        f">chrX [format={CONSENSUS_FASTA_FORMAT_VERSION}]\nR\n>chrY\n"
        + "N" * 50_000
        + "A" * 10_000
        + "\n",
        encoding="utf-8",
    )
    mom = _write_cfa(tmp_path / "mom.cfa", {"chrX": "A"}, sample="MOM", compress=False)

    def x_mode() -> str:
        result = phase_cfasta_trio(
            kid,
            mother_path=mom,
            region="chrX",
            maternal_out=tmp_path / "maternal.hfna",
            paternal_out=tmp_path / "paternal.hfna",
            compress=False,
        )
        return result.contigs[0].mode

    unindexed = x_mode()
    build_fasta_indexes(kid)
    assert unindexed == x_mode() == "diploid"


def test_phase_releases_private_index_before_staging_cleanup(tmp_path: Path) -> None:
    from wgsextract_cli.core.raw._cfasta_phase_alleles import HaploidFastaWriter

    with output_publication_scope():
        writer = HaploidFastaWriter(tmp_path / "maternal.hfna", compress=False)
        try:
            writer.write_raw(">chr1\nAC\n")
            staged = writer.stage()
            index = next(path for path in staged if path.suffix == ".fai")
            with publication_lock(index, timeout=0):
                assert index.read_text(encoding="ascii").startswith("chr1\t2\t")
        finally:
            writer.close(publish=False)
        assert not index.parent.exists()


def test_paternal_compression_failure_preserves_both_haplotypes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.raw import _cfasta_phase_alleles as writers

    kid = _write_cfa(tmp_path / "kid.cfa", {"chr1": "R"}, sample="KID", compress=False)
    mom = _write_cfa(tmp_path / "mom.cfa", {"chr1": "A"}, sample="MOM", compress=False)
    mat = tmp_path / "maternal.hfna.gz"
    pat = tmp_path / "paternal.hfna.gz"
    mat.write_bytes(b"old maternal")
    pat.write_bytes(b"old paternal")
    run = writers.run_command

    def compress(command: list[str], **kwargs: Any) -> Any:
        if b"[haplotype=paternal]" in Path(command[-1]).read_bytes():
            raise OSError("paternal compression failed")
        return run(command, **kwargs)

    monkeypatch.setattr(writers, "run_command", compress)
    with pytest.raises(OSError, match="paternal compression failed"):
        phase_cfasta_trio(kid, mother_path=mom, maternal_out=mat, paternal_out=pat)
    assert mat.read_bytes() == b"old maternal"
    assert pat.read_bytes() == b"old paternal"


def test_raw_phase_duo_mother_only_and_unphased_n_masking(tmp_path: Path):
    """Duo phasing (mother-only) resolves het sites where mother is hom and masks double-het with --unphased n."""
    mom = _write_cfa(
        tmp_path / "mom.cfa",
        {"chr1": "AARGC"},
        sample="MOM",
        compress=False,
    )
    kid = _write_cfa(
        tmp_path / "kid.cfa",
        {"chr1": "ARRSK"},
        sample="KID",
        compress=False,
    )
    # pos 1: A vs A -> hom A/A
    # pos 2: R (A/G), mom=A/A -> mat=A, pat=G (phased!)
    # pos 3: R (A/G), mom=R (A/G), no dad -> unphased -> 'N' with --unphased n!
    # pos 4: S (C/G), mom=G/G -> mat=G, pat=C (phased!)
    # pos 5: K (G/T), mom=C/C -> Mendelian violation -> 'N' with --unphased n!
    res = api.consensus.phase(
        api.ConsensusPhaseParams(
            input=kid,
            mother=mom,
            unphased="n",
            compress=False,
            html=False,
            outdir=tmp_path / "duo_out",
        )
    )
    assert res.metrics["het_phased"] == 2
    assert res.metrics["het_unphased"] == 2
    assert res.metrics["mendelian_violations"] == 1
    assert not (tmp_path / "duo_out/kid_phase.html").exists()

    mat_seqs = _read_hfna(tmp_path / "duo_out/kid_maternal.cfa")
    pat_seqs = _read_hfna(tmp_path / "duo_out/kid_paternal.cfa")
    assert mat_seqs["chr1"] == "AANGN"
    assert pat_seqs["chr1"] == "AGNCN"


@pytest.mark.parametrize("compress", [True, False])
def test_raw_phase_indexes_outputs_under_parent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compress: bool
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    kid = _write_cfa(work / "kid.cfa", {"chr1": "AR"}, sample="KID", compress=False)
    mom = _write_cfa(work / "mom.cfa", {"chr1": "AA"}, sample="MOM", compress=False)

    rc, _stdout, stderr = run_cli_in_process(
        [
            "consensus", "phase", "--input", str(kid), "--mother", str(mom),
            "--outdir", "../results", "--no-html", "--threads", "1",
            "--compress" if compress else "--no-compress",
        ]
    )  # fmt: skip
    assert rc == 0, stderr

    suffix = ".cfa.gz" if compress else ".cfa"
    for label, sequence in (("maternal", "AA"), ("paternal", "AG")):
        fasta = tmp_path / "results" / f"kid_{label}{suffix}"
        assert _read_hfna(fasta) == {"chr1": sequence}
        assert Path(f"{fasta}.fai").read_text(encoding="utf-8").startswith("chr1\t2\t")
        if compress:
            assert Path(f"{fasta}.gzi").is_file()


def test_raw_phase_requires_at_least_one_parent(tmp_path: Path):
    """consensus phase rejects invocations with neither --mother nor --father."""
    kid = _write_cfa(
        tmp_path / "kid.cfa", {"chr1": "ACGT"}, sample="KID", compress=False
    )
    with pytest.raises(Exception, match="at least one parent"):
        api.ConsensusPhaseParams(input=kid)


def test_raw_phase_review_regressions(tmp_path: Path):
    """Regressions for anchor_alleles composite phasing, missing parent ins, uniparental het, build/length validation."""
    from wgsextract_cli.api._runtime import CommandFailed
    from wgsextract_cli.core.raw.consensus_codes import parse_fasta_header

    # 1. [anchor_alleles=AG,C] phased cleanly by composite alleles (even on M=AG/C vs F=C).
    # Also test parent lowercase with missing insertion contig stays unknown (not phased!),
    # impossible hom insertion triggers Mendelian violation, and compound-het unphased preserves [alleles=...].
    mom_raw = tmp_path / "mom_reg.cfa"
    dad_raw = tmp_path / "dad_reg.cfa"
    kid_raw = tmp_path / "kid_reg.cfa"

    # pos 1: kid has 'm' with [anchor_alleles=AG,C]; mom has 'm' with [anchor_alleles=AG,C]; dad has 'M' (no ins) -> mat='a'+G, pat='C'!
    # pos 2: kid has 'a' het 'TT' ('VV'); mom has lowercase 'a' WITHOUT insertion contig (unknown); dad has 'VV' (TT/None) -> stays unphased (ins_unphased += 1)!
    # pos 3: kid has 'a' hom insertion 'GG'; mom has 'A' (no ins); dad has 'A' -> impossible hom ins -> mendelian_violations += 1!
    # pos 4: kid has 'a' compound het insertion [alleles=AT,GC]; both parents ambiguous 'a' with [alleles=AT,GC] -> unphased, preserves [alleles=AT,GC]!
    mom_raw.write_text(
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=MOM[bad]] [reference=GRCh38] [LN=10]\n"
        "maAaAAAAAA\n"
        ">chrM [LN=6]\nAAAAAA\n"
        ">chr1_1 [anchor=chr1:1] [anchor_alleles=AG,C] [LN=1]\nH\n"
        ">chr1_4 [anchor=chr1:4] [alleles=AT,GC] [LN=2]\nRY\n",
        encoding="utf-8",
    )
    dad_raw.write_text(
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DAD] [reference=hg38] [LN=10]\n"
        "MaAaAAAAAA\n"
        ">chrM [LN=6]\nCCCCCC\n"
        ">chr1_2 [anchor=chr1:2] [LN=2]\nVV\n"
        ">chr1_4 [anchor=chr1:4] [alleles=AT,GC] [LN=2]\nRY\n",
        encoding="utf-8",
    )
    kid_raw.write_text(
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=KID[x]] [reference=GRCh38] [LN=10]\n"
        "maaaAAAAAA\n"
        ">chrM [LN=6]\nARAAAT\n"
        ">chr1_1 [anchor=chr1:1] [anchor_alleles=AG,C] [LN=1]\nH\n"
        ">chr1_2 [anchor=chr1:2] [LN=2]\nVV\n"
        ">chr1_3 [anchor=chr1:3] [LN=2]\nGG\n"
        ">chr1_4 [anchor=chr1:4] [alleles=AT,GC] [LN=2]\nRY\n",
        encoding="utf-8",
    )

    res = api.consensus.phase(
        api.ConsensusPhaseParams(
            input=kid_raw,
            mother=mom_raw,
            father=dad_raw,
            compress=False,
            outdir=tmp_path / "reg_out",
        )
    )
    mat_seqs = _read_hfna(tmp_path / "reg_out/kid_reg_maternal.cfa")
    pat_seqs = _read_hfna(tmp_path / "reg_out/kid_reg_paternal.cfa")
    # pos 1 composite phased: mat='a' + chr1_1='G', pat='C' (no chr1_1)
    assert mat_seqs["chr1"][0] == "a" and pat_seqs["chr1"][0] == "C"
    assert mat_seqs["chr1_1"] == "G" and "chr1_1" not in pat_seqs
    # pos 2 parent missing ins contig -> unphased (both keep VV insertion)
    assert res.metrics["ins_unphased"] >= 2
    assert res.metrics["mendelian_violations"] >= 1
    # pos 4 preserves [alleles=AT,GC] in header
    hdr_lines = [
        ln
        for ln in (tmp_path / "reg_out/kid_reg_maternal.cfa")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.startswith(">chr1_4")
    ]
    assert (
        hdr_lines and parse_fasta_header(hdr_lines[0]).modifiers["alleles"] == "AT,GC"
    )
    # chrM pos 2 het 'R' was NOT counted as homozygous, stayed unphased IUPAC 'R'
    assert mat_seqs["chrM"] == "ARAAAT" and pat_seqs["chrM"] == "NNNNNN"
    chrm_row = next(c for c in res.details["contigs"] if c["contig"] == "chrM")
    assert chrm_row["het_total"] == 1 and chrm_row["homozygous"] == 5

    # Header modifiers sanitized (no nested [brackets] breaking parser)
    first_hdr = (
        (tmp_path / "reg_out/kid_reg_maternal.cfa")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    parsed_hdr = parse_fasta_header(first_hdr)
    assert "[" not in parsed_hdr.modifiers["proband"]

    # 2. Mother vs father build mismatch caught even when proband build is unknown; length mismatch caught upfront.
    no_build_kid = _write_cfa(
        tmp_path / "nb_kid.cfa",
        {"chr1": "AAAA"},
        sample="NB",
        reference="",
        compress=False,
    )
    m37 = _write_cfa(
        tmp_path / "m37.cfa",
        {"chr1": "AAAA"},
        sample="M",
        reference="GRCh37",
        compress=False,
    )
    f38 = _write_cfa(
        tmp_path / "f38.cfa",
        {"chr1": "AAAA"},
        sample="F",
        reference="GRCh38",
        compress=False,
    )
    with pytest.raises(CommandFailed, match="Build mismatch"):
        api.consensus.phase(
            api.ConsensusPhaseParams(
                input=no_build_kid,
                mother=m37,
                father=f38,
                compress=False,
                outdir=tmp_path / "err1",
            )
        )
    short_m = _write_cfa(
        tmp_path / "short_m.cfa",
        {"chr1": "AAA"},
        sample="SM",
        reference="GRCh38",
        compress=False,
    )
    with pytest.raises(CommandFailed, match="length mismatch"):
        api.consensus.phase(
            api.ConsensusPhaseParams(
                input=kid_raw, mother=short_m, compress=False, outdir=tmp_path / "err2"
            )
        )

    # 3. Mixed indexed proband + unindexed parent preserves parent insertions.
    idx_kid = _write_cfa(
        tmp_path / "idx_kid.cfa.gz",
        {"chr1": "AAaAA"},
        sample="IKID",
        insertions=[("chr1", 3, "KK")],
        compress=True,
    )
    unidx_mom = _write_cfa(
        tmp_path / "unidx_mom.cfa",
        {"chr1": "AAaAA"},
        sample="UMOM",
        insertions=[("chr1", 3, "TT")],
        compress=False,
    )
    unidx_dad = _write_cfa(
        tmp_path / "unidx_dad.cfa",
        {"chr1": "AAaAA"},
        sample="UDAD",
        insertions=[("chr1", 3, "GG")],
        compress=False,
    )
    for parent in (unidx_mom, unidx_dad):
        Path(f"{parent}.fai").unlink()
        with ConsensusFastaReader(parent) as reader:
            assert not reader.indexed
    with ConsensusFastaReader(idx_kid) as reader:
        assert reader.indexed
    # The API prepares private indexes; call the engine to cover streaming parents.
    mix_out = tmp_path / "mix_out"
    mix_out.mkdir()
    res_mix = phase_cfasta_trio(
        idx_kid,
        mother_path=unidx_mom,
        father_path=unidx_dad,
        maternal_out=mix_out / "idx_kid_maternal.hfna",
        paternal_out=mix_out / "idx_kid_paternal.hfna",
        compress=False,
    )
    assert res_mix.totals.ins_phased == 1
    mix_mat = _read_hfna(tmp_path / "mix_out/idx_kid_maternal.hfna")
    mix_pat = _read_hfna(tmp_path / "mix_out/idx_kid_paternal.hfna")
    assert mix_mat["chr1_3"] == "TT" and mix_pat["chr1_3"] == "GG"

    # 4. --region preserves coordinate slice in output header & insertion anchor stays in bounds.
    region_kid = _write_cfa(
        tmp_path / "reg_slice_kid.cfa.gz",
        {"chr1": "AAAAaAAAAA"},
        sample="RKID",
        insertions=[("chr1", 5, "VV")],
        compress=True,
    )
    region_mom = _write_cfa(
        tmp_path / "reg_slice_mom.cfa.gz",
        {"chr1": "AAAAaAAAAA"},
        sample="RMOM",
        insertions=[("chr1", 5, "VV")],
        compress=True,
    )
    region_dad = _write_cfa(
        tmp_path / "reg_slice_dad.cfa.gz",
        {"chr1": "AAAAAAAAAA"},
        sample="RDAD",
        compress=True,
    )
    api.consensus.phase(
        api.ConsensusPhaseParams(
            input=region_kid,
            mother=region_mom,
            father=region_dad,
            region="chr1:3-8",
            compress=False,
            outdir=tmp_path / "region_out",
        )
    )
    reg_mat = _read_hfna(tmp_path / "region_out/reg_slice_kid_maternal.cfa")
    assert "chr1:3-8" in reg_mat and len(reg_mat["chr1:3-8"]) == 6
    assert reg_mat["chr1:3-8"][2] == "a" and reg_mat["chr1_5"] == "TT"

    # 5. De novo [anchor_alleles=AG,C] on phased het anchor stays valid in iupac & n modes.
    dn_mom = tmp_path / "dn_mom.cfa"
    dn_dad = tmp_path / "dn_dad.cfa"
    dn_kid = tmp_path / "dn_kid.cfa"
    dn_mom.write_text(
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DM] [reference=GRCh38] [LN=4]\nCAAA\n",
        encoding="utf-8",
    )
    dn_dad.write_text(
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DF] [reference=GRCh38] [LN=4]\nAAAA\n",
        encoding="utf-8",
    )
    dn_kid.write_text(
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] [assembly_type=diploid] [name=DK] [reference=GRCh38] [LN=4]\nmAAA\n"
        ">chr1_1 [anchor=chr1:1] [anchor_alleles=AG,C] [LN=1]\nH\n",
        encoding="utf-8",
    )
    res_iupac = api.consensus.phase(
        api.ConsensusPhaseParams(
            input=dn_kid,
            mother=dn_mom,
            father=dn_dad,
            unphased="iupac",
            compress=False,
            outdir=tmp_path / "dn_iupac",
        )
    )
    assert (
        res_iupac.metrics["het_phased"] == 0 and res_iupac.metrics["het_unphased"] == 1
    )
    assert res_iupac.metrics["mendelian_violations"] == 1
    dn_mat = _read_hfna(tmp_path / "dn_iupac/dn_kid_maternal.cfa")
    dn_pat = _read_hfna(tmp_path / "dn_iupac/dn_kid_paternal.cfa")
    assert dn_mat["chr1"][0] == "m" and dn_pat["chr1"][0] == "m"
    with ConsensusFastaReader(tmp_path / "dn_iupac/dn_kid_maternal.cfa") as r:
        ins = r.fetch_insertion("chr1", 1)
        assert ins is not None and ins.anchor_alleles == ("AG", "C")

    res_n = api.consensus.phase(
        api.ConsensusPhaseParams(
            input=dn_kid,
            mother=dn_mom,
            father=dn_dad,
            unphased="n",
            compress=False,
            outdir=tmp_path / "dn_n",
        )
    )
    assert res_n.metrics["het_phased"] == 0 and res_n.metrics["het_unphased"] == 1
    dn_n_mat = _read_hfna(tmp_path / "dn_n/dn_kid_maternal.cfa")
    dn_n_pat = _read_hfna(tmp_path / "dn_n/dn_kid_paternal.cfa")
    assert dn_n_mat["chr1"][0] == "N" and "chr1_1" not in dn_n_mat
    assert dn_n_pat["chr1"][0] == "N" and "chr1_1" not in dn_n_pat


def test_2643_vectorized_phase_lut_and_window_sweep_equivalence(
    tmp_path: Path,
) -> None:
    """#2643: vectorized phasing LUTs, male_x_par spans, and linear window sweeps match scalar semantics."""
    from wgsextract_cli.core.raw import cfasta_phase
    from wgsextract_cli.core.raw._cfasta_phase_alleles import (
        ContigPhaseStats,
        HaploidFastaWriter,
        base_class_lut,
        diploid_phase_tables,
        phase_single_base_ord,
        phase_uniparental_site,
        uniparental_phase_tables,
    )

    # 1. Exhaustive equivalence across all diploid/IUPAC/lowercase/U/unknown ASCII codes.
    alphabet = b"ACGTURYSWKMBDHV-NacgturyswkmbdhvnX\x00"
    for iupac in (True, False):
        mat_lut, pat_lut, cat_lut = diploid_phase_tables(iupac)
        for k_b in alphabet:
            k_cls = int(base_class_lut()[k_b])
            for m_b in b"ACGTURYB-Na\x00":
                m_cls = int(base_class_lut()[m_b])
                for f_b in b"ACGTURYS-Nt\x00":
                    f_cls = int(base_class_lut()[f_b])
                    idx = (k_cls << 8) | (m_cls << 4) | f_cls
                    exp = phase_single_base_ord(k_b, m_b, f_b, iupac_unphased=iupac)
                    assert int(mat_lut[idx]) == exp[0]
                    assert int(pat_lut[idx]) == exp[1]
                    cat = int(cat_lut[idx])
                    assert (cat == 0) == bool(exp[3])
                    assert (cat in (1, 2)) == bool(exp[4])
                    assert (cat == 3) == bool(exp[6])
                    assert (cat in (4, 5)) == bool(exp[7])
                    assert (cat in (2, 5)) == bool(exp[8])

    for u_mode in ("iupac", "n"):
        act_lut, ucat_lut = uniparental_phase_tables(u_mode)
        for k_b in alphabet:
            k_cls = int(base_class_lut()[k_b])
            for p_b in b"ACGTURYB-Na\x00":
                p_cls = int(base_class_lut()[p_b])
                idx = (k_cls << 4) | p_cls
                exp_u = phase_uniparental_site(
                    chr(k_b),
                    None,
                    chr(p_b) if p_b else None,
                    None,
                    unphased_mode=u_mode,
                )
                assert int(act_lut[idx]) == ord(exp_u.active_base)
                ucat = int(ucat_lut[idx])
                assert (ucat == 0) == bool(exp_u.unread)
                assert (ucat in (1, 2)) == bool(exp_u.homozygous)
                assert (ucat in (3, 4)) == bool(exp_u.het_total)
                assert (ucat in (2, 4)) == bool(exp_u.violations)

    # 2. Multi-window linear sweep across 3 real 262,144 bp windows (530,000 bp):
    # window 1 has insertions at pos 3 and boundary pos 262,144; window 2 has insertion
    # at adjacent pos 262,145; window 3 has insertion at pos 524,300; chr2 has empty insertions.
    win = 262_144
    total_len = win * 2 + 5_000
    k_chars = ["A"] * total_len
    m_chars = ["A"] * total_len
    f_chars = ["A"] * total_len
    # Het SNVs spanning window boundaries
    for pos1 in (2, win - 1, win + 2, total_len - 1):
        k_chars[pos1 - 1], m_chars[pos1 - 1], f_chars[pos1 - 1] = "R", "A", "G"
    # Insertions at start, exact window boundary (win & win+1), and window 3
    for pos1 in (3, win, win + 1, win * 2 + 100):
        k_chars[pos1 - 1] = "a"
    m_chars[2] = "a"
    m_chars[win - 1] = "a"
    f_chars[win] = "a"
    f_chars[win * 2 + 99] = "a"

    kid_seq = "".join(k_chars)
    mom_seq = "".join(m_chars)
    dad_seq = "".join(f_chars)
    mom = _write_cfa(
        tmp_path / "m.cfa",
        {"chr1": mom_seq, "chr2": "C" * 100},
        sample="M",
        insertions=[("chr1", 3, "VV"), ("chr1", win, "VV")],
        compress=False,
    )
    dad = _write_cfa(
        tmp_path / "f.cfa",
        {"chr1": dad_seq, "chr2": "C" * 100},
        sample="F",
        insertions=[("chr1", win + 1, "VV"), ("chr1", win * 2 + 100, "VV")],
        compress=False,
    )
    kid = _write_cfa(
        tmp_path / "k.cfa",
        {"chr1": kid_seq, "chr2": "C" * 100},
        sample="K",
        insertions=[
            ("chr1", 3, "VV"),
            ("chr1", win, "VV"),
            ("chr1", win + 1, "VV"),
            ("chr1", win * 2 + 100, "VV"),
        ],
        compress=False,
    )

    mat_p = tmp_path / "mat_idx.hfna"
    pat_p = tmp_path / "pat_idx.hfna"
    res = cfasta_phase.phase_cfasta_trio(
        kid,
        mother_path=mom,
        father_path=dad,
        maternal_out=mat_p,
        paternal_out=pat_p,
        compress=False,
    )
    mat_seqs = _read_hfna(mat_p)
    pat_seqs = _read_hfna(pat_p)
    assert res.totals.het_phased == 4 and res.totals.ins_phased == 4
    assert mat_seqs["chr1_3"] == "TT" and mat_seqs[f"chr1_{win}"] == "TT"
    assert f"chr1_{win + 1}" not in mat_seqs and pat_seqs[f"chr1_{win + 1}"] == "TT"
    assert pat_seqs[f"chr1_{win * 2 + 100}"] == "TT"
    assert mat_seqs["chr2"] == "C" * 100 and pat_seqs["chr2"] == "C" * 100

    # Verify unindexed path matches indexed path identically.
    Path(f"{kid}.fai").unlink()
    mat_u = tmp_path / "mat_unidx.hfna"
    pat_u = tmp_path / "pat_unidx.hfna"
    res_u = cfasta_phase.phase_cfasta_trio(
        kid,
        mother_path=mom,
        father_path=dad,
        maternal_out=mat_u,
        paternal_out=pat_u,
        compress=False,
    )
    assert _read_hfna(mat_u) == mat_seqs and _read_hfna(pat_u) == pat_seqs
    assert res_u.totals.to_dict() == res.totals.to_dict()

    # 3. Direct male_x_par span check across PAR1 (1..3), non-PAR (4..7), PAR2 (8..10).
    mat_x = tmp_path / "x_mat.hfna"
    pat_x = tmp_path / "x_pat.hfna"
    mw = HaploidFastaWriter(mat_x, compress=False)
    pw = HaploidFastaWriter(pat_x, compress=False)
    st_x = ContigPhaseStats(contig="chrX", length=10, mode="male_x_par")
    mw.write_raw(">chrX [LN=10]\n")
    pw.write_raw(">chrX [LN=10]\n")
    cfasta_phase._phase_chunk(
        "chrX",
        1,
        b"ARARARARAR",
        b"AAAAAAAAAA",
        b"GGGGGGGGGG",
        k_ins={},
        m_ins={},
        f_ins={},
        mode="male_x_par",
        x_nonpar=(4, 7),
        unphased_mode="iupac",
        has_mom=True,
        has_dad=True,
        stats=st_x,
        mat_writer=mw,
        pat_writer=pw,
    )
    mw.finish_contig()
    pw.finish_contig()
    mw.close(publish=True)
    pw.close(publish=True)
    # pos 1..3 diploid (A, A/G, A), pos 4..7 maternal_only (R, A, R, A -> pat NNNN), pos 8..10 diploid (A/G, A, A/G)
    assert _read_hfna(mat_x)["chrX"] == "AAARARAAAA"
    assert _read_hfna(pat_x)["chrX"] == "AGANNNNGAG"
    assert st_x.het_phased == 3 and st_x.het_unphased == 2


def test_haploid_fasta_writer_non_ascii_str_wrap_state_and_invalid_bytes(
    tmp_path: Path,
) -> None:
    """HaploidFastaWriter wraps non-ASCII str chunks by character and rejects invalid bytes atomically."""
    from wgsextract_cli.core.raw._cfasta_phase_alleles import HaploidFastaWriter

    out_path = tmp_path / "wrap_check.hfna"
    writer = HaploidFastaWriter(out_path, compress=False)
    try:
        # Invalid bytes on an empty writer must leave output empty and wrap column at 0.
        with pytest.raises(UnicodeDecodeError):
            writer.write_sequence_chunk(b"A" * 160 + b"\xff")
        writer._handle.flush()
        assert writer._plain_path.read_text(encoding="utf-8") == ""

        writer.write_raw(">chr1\n")
        writer.write_sequence_chunk(b"A" * 50)
        writer.write_sequence_chunk("é" * 40)
        writer.write_sequence_chunk(b"C" * 155)
        writer.write_sequence_chunk("ü" * 160)
        writer.write_sequence_chunk("")
        writer.write_sequence_chunk(b"")

        # Invalid non-ASCII byte buffers mid-line must raise without writing partial output or altering wrap column.
        for bad in (
            b"G" * 160 + b"\xff",
            bytearray(b"G" * 160 + b"\xff"),
            memoryview(b"G" * 160 + b"\xff"),
        ):
            with pytest.raises(UnicodeDecodeError):
                writer.write_sequence_chunk(bad)

        writer.write_sequence_chunk(memoryview(b"T" * 75))
        writer.write_sequence_chunk("G" * 3)
        writer.finish_contig()
        writer._handle.flush()
        raw_text = writer._plain_path.read_text(encoding="utf-8")
    finally:
        writer.close(publish=False)

    assert raw_text == (
        ">chr1\n"
        + ("A" * 50 + "é" * 30)
        + "\n"
        + ("é" * 10 + "C" * 70)
        + "\n"
        + ("C" * 80)
        + "\n"
        + ("C" * 5 + "ü" * 75)
        + "\n"
        + ("ü" * 80)
        + "\n"
        + ("ü" * 5 + "T" * 75)
        + "\n"
        + "GGG\n"
    )


def test_raw_phase_refuses_overwriting_parent_or_proband_input(tmp_path: Path) -> None:
    """Phasing must refuse when maternal/paternal .cfa outputs would overwrite an input."""
    out_dir = tmp_path / "results"
    out_dir.mkdir()
    kid = tmp_path / "kid.cfa"
    mom = out_dir / "kid_maternal.cfa"
    content = (
        f">chr1 [format={CONSENSUS_FASTA_FORMAT_VERSION}] "
        "[assembly_type=diploid] [LN=4]\nACGT\n"
    )
    kid.write_text(content, encoding="utf-8")
    mom.write_text(content, encoding="utf-8")

    res = api.consensus.phase(
        api.ConsensusPhaseParams(
            input=kid,
            mother=mom,
            compress=False,
            outdir=out_dir,
        ),
        check=False,
    )
    assert res.exit_code != 0
    assert res.error is not None
    assert "would overwrite mother input" in res.error.message
    assert mom.read_text(encoding="utf-8") == content
