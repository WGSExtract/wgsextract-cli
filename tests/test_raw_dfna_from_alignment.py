"""``consensus dfasta`` from a BAM/CRAM: it calls the sample's gVCF, then
converts it to a diploid consensus FASTA (.dfna), in one run."""

from __future__ import annotations

import gzip
import os
import random
import shutil
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli import api
from wgsextract_cli.api import ConsensusDfastaParams
from wgsextract_cli.commands.consensus.apply import is_gvcf
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _resolve_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _run_dfna_pysam_query(
    cmd: Sequence[Any],
    *,
    samtools_expected: Path | None,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if any(not isinstance(item, (str, os.PathLike)) for item in cmd[1:]):
        return None
    args = [str(item) for item in cmd[1:]]

    if _matches_tool(exe, samtools_expected, path_env):
        # samtools view -H [-T <ref>] <bam>
        if (len(args) == 3 and args[0] == "view" and args[1] == "-H") or (
            len(args) == 5
            and args[0] == "view"
            and args[1] == "-H"
            and args[2] == "-T"
            and bool(args[3])
            and not args[3].startswith("-")
            and Path(args[3]).is_file()
        ):
            target = args[-1]
            if (
                not target.endswith(".bam")
                or target.startswith("-")
                or not Path(target).is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, "rb", check_sq=False) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # samtools idxstats [-@ N] <bam>
        if (len(args) == 2 and args[0] == "idxstats") or (
            len(args) == 4
            and args[0] == "idxstats"
            and args[1] == "-@"
            and args[2].isdigit()
        ):
            target = args[-1]
            if (
                not target.endswith(".bam")
                or target.startswith("-")
                or not Path(target).is_file()
                or not Path(f"{target}.bai").is_file()
            ):
                return None
            with _PYSAM_LOCK:
                try:
                    return (0, str(_pysam.idxstats(target)), "")
                except (_pysam.SamtoolsError, OSError, ValueError):
                    return None

        # samtools faidx [--fai-idx <fai> [--gzi-idx <gzi>]] <fasta>
        faidx_args: list[str] | None = None
        target = ""
        if len(args) == 2 and args[0] == "faidx":
            target = args[1]
            if target and not target.startswith("-"):
                faidx_args = [target]
        elif len(args) == 4 and args[0] == "faidx" and args[1] == "--fai-idx":
            fai, target = args[2], args[3]
            if (
                fai
                and target
                and not fai.startswith("-")
                and not target.startswith("-")
            ):
                faidx_args = ["--fai-idx", fai, target]
        elif (
            len(args) == 6
            and args[0] == "faidx"
            and args[1] == "--fai-idx"
            and args[3] == "--gzi-idx"
        ):
            fai, gzi, target = args[2], args[4], args[5]
            if (
                fai
                and gzi
                and target
                and not fai.startswith("-")
                and not gzi.startswith("-")
                and not target.startswith("-")
            ):
                faidx_args = ["--fai-idx", fai, "--gzi-idx", gzi, target]
        if faidx_args is not None and Path(target).is_file():
            with _PYSAM_LOCK:
                try:
                    _pysam.faidx(*faidx_args)
                    return (0, "", "")
                except (_pysam.SamtoolsError, OSError, ValueError):
                    return None
        return None

    if _matches_tool(exe, bcftools_expected, path_env):
        if (len(args) == 3 and args[0] == "view" and args[1] == "-h") or (
            len(args) == 4
            and args[0] == "view"
            and args[1] == "--no-version"
            and args[2] == "-h"
        ):
            target = args[-1]
            if target == "-" or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if len(args) == 3 and args[0] == "query" and args[1] == "-l":
            target = args[2]
            if target == "-" or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    out = "\n".join(samples) + "\n" if samples else ""
                    return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        if (len(args) == 4 and args[:3] == ["-f", "-p", "vcf"]) or (
            len(args) == 3 and args[:2] == ["-p", "vcf"]
        ):
            force = args[0] == "-f"
            target = args[-1]
            tbi = Path(f"{target}.tbi")
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
                or (not force and tbi.exists())
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


def _install_fast_dfna_queries(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    if _pysam is None:
        return None
    samtools_expected = _resolve_tool("samtools")
    bcftools_expected = _resolve_tool("bcftools")
    tabix_expected = _resolve_tool("tabix")
    if (
        samtools_expected is None
        and bcftools_expected is None
        and tabix_expected is None
    ):
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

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
            and cmd
            and isinstance(cmd[0], str)
        ):
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            if (
                same_cwd
                and stdin in (None, subprocess.DEVNULL)
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                handled = _run_dfna_pysam_query(
                    cmd,
                    samtools_expected=samtools_expected,
                    bcftools_expected=bcftools_expected,
                    tabix_expected=tabix_expected,
                    path_env=env["PATH"],
                )
                if handled is not None:
                    rc, out_text, err_text = handled
                    text_mode = bool(
                        kwargs.get("text")
                        or kwargs.get("universal_newlines")
                        or kwargs.get("encoding") is not None
                    )
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        out_text,
                        text=text_mode,
                        fallback_stream=sys.stdout,
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"),
                        err_text,
                        text=text_mode,
                        fallback_stream=sys.stderr,
                    )
                    return _CompletedProcess(
                        [str(item) for item in cmd],
                        rc,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_dfna_from_alignment_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_dfna_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


def _snp_sample_spec() -> tuple[str, list[str], list[tuple[str, str, str, str, str]]]:
    contig = "chr1"
    rng = random.Random(7)
    ref = "".join(rng.choice("ACGT") for _ in range(3000))
    sample, calls = list(ref), []
    for pos in (1000, 1550):
        sample[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[ref[pos - 1]]
        calls.append((contig, str(pos), ref[pos - 1], sample[pos - 1], "1/1"))
    lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:{contig}\tLN:3000",
        "@RG\tID:rg\tSM:S",
    ]
    for i, start in enumerate(range(500, 2400, 5)):
        lines.append(
            f"r{i}\t{16 if i % 2 else 0}\t{contig}\t{start}\t60\t100M\t*\t0\t0\t"
            f"{''.join(sample[start - 1 : start + 99])}\t{'I' * 100}\tRG:Z:rg"
        )
    return ref, lines, calls


@pytest.fixture(scope="module")
def _cached_bam_snp_sample(tmp_path_factory: pytest.TempPathFactory) -> Path:
    ref, lines, _calls = _snp_sample_spec()
    fasta_bytes = f">chr1\n{ref}\n".encode()
    sam_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    samtools = get_tool_path("samtools")
    assert samtools is not None

    def _build(root: Path) -> None:
        fasta = root / "ref.fa"
        fasta.write_bytes(fasta_bytes)
        run_command([samtools, "faidx", str(fasta)])
        fai = root / "ref.fa.fai"
        fai.write_bytes(fai.read_bytes().replace(b"\r\n", b"\n"))
        run_command(
            [samtools, "dict", "-a", "GRCh38", "-o", str(root / "ref.dict"), str(fasta)]
        )
        sam = root / "s.sam"
        sam.write_bytes(sam_bytes)
        bam = root / "s.bam"
        run_command([samtools, "sort", "-o", str(bam), str(sam)])
        run_command([samtools, "index", str(bam)])
        sam.unlink()

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "raw-dfna-bam-sample"),
        fasta_bytes + b"\0" + sam_bytes + b"\0GRCh38",
        source_files=(Path(__file__),),
        tools=(samtools,),
        names=("ref.fa", "ref.fa.fai", "ref.dict", "s.bam", "s.bam.bai"),
        build=_build,
    )


def _stage_bam_snp_sample(cached: Path, work: Path) -> Namespace:
    """Copy cached GRCh38 BAM+FASTA+indexes into ``work`` without an unused CRAM."""
    _, _, calls = _snp_sample_spec()
    for name in ("ref.fa", "ref.fa.fai", "ref.dict", "s.bam", "s.bam.bai"):
        shutil.copy2(cached / name, work / name)
    return Namespace(ref=str(work / "ref.fa"), bam=str(work / "s.bam"), calls=calls)


def test_to_fasta_from_a_bam_calls_its_gvcf_first(
    tmp_path: Path, _cached_bam_snp_sample: Path
) -> None:
    # A BAM/CRAM runs the gVCF call and the conversion in one command.
    sample = _stage_bam_snp_sample(_cached_bam_snp_sample, tmp_path)
    result = api.consensus.dfasta(
        ConsensusDfastaParams(
            input=Path(sample.bam), ref=Path(sample.ref), outdir=tmp_path / "o"
        )
    )
    roles = {o.role: Path(o.path) for o in result.outputs}
    gvcf_path = roles.get("merged_variants") or roles["reference_evidence"]
    assert gvcf_path.name in ("s_snp.indel.cnv.g.vcf.gz", "s_snp.indel.g.vcf.gz")
    assert is_gvcf(str(gvcf_path))
    dfna = roles["diploid_consensus_fasta"]
    assert dfna.name == "s.dfna.gz"
    text = gzip.decompress(dfna.read_bytes()).decode()
    sequence = "".join(text.split(">chr1", 1)[1].splitlines()[1:]).split(">")[0]
    ref = "".join(Path(sample.ref).read_text(encoding="utf-8").splitlines()[1:])
    for _chrom, pos, ref_base, alt, _gt in sample.calls:
        assert ref[int(pos) - 1] == ref_base
        assert sequence[int(pos) - 1] == alt  # homozygous ALT
    assert sequence[1500 - 1] == ref[1500 - 1]  # covered reference
    assert sequence[100 - 1] == "N"  # no reads there: unread ('N')


def test_to_fasta_refuses_to_write_over_its_bam_before_calling(
    tmp_path: Path, _cached_bam_snp_sample: Path
) -> None:
    # PR #1937 review: --output naming the BAM itself is refused up front,
    # not checked only against the gVCF it calls.
    sample = _stage_bam_snp_sample(_cached_bam_snp_sample, tmp_path)
    before = Path(sample.bam).read_bytes()
    result = api.consensus.dfasta(
        ConsensusDfastaParams(
            input=Path(sample.bam),
            ref=Path(sample.ref),
            outdir=tmp_path / "o",
            output=Path(sample.bam),
        ),
        check=False,
    )
    assert result.exit_code and "would overwrite the input" in result.error.message
    assert Path(sample.bam).read_bytes() == before
    assert not (tmp_path / "o" / "s_snp.indel.g.vcf.gz").exists()
    assert not (tmp_path / "o" / "s_snp.indel.cnv.g.vcf.gz").exists()


def test_1969_cli_uncalled_n_accepted_and_removed_flags_rejected(
    tmp_path: Path,
) -> None:
    """#1969: CLI accepts --uncalled n and rejects removed --mask-ref-n / --uncalled dot."""
    from wgsextract_cli.cli.parser import build_parser

    parser, _ = build_parser(lazy=True)
    parsed = parser.parse_args(
        [
            "consensus",
            "dfasta",
            "--input",
            str(tmp_path / "in.g.vcf.gz"),
            "--ref",
            str(tmp_path / "ref.fa"),
            "--uncalled",
            "n",
        ]
    )
    assert parsed.uncalled == "n"
    for bad_args in (
        [
            "consensus",
            "dfasta",
            "--input",
            "in.g.vcf.gz",
            "--ref",
            "ref.fa",
            "--mask-ref-n",
        ],
        [
            "consensus",
            "dfasta",
            "--input",
            "in.g.vcf.gz",
            "--ref",
            "ref.fa",
            "--uncalled",
            "dot",
        ],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(bad_args)
