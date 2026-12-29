"""`data get gnomad-sv` and `annotate gnomad-sv`: SV population frequencies (#618).

Real bcftools, bgzip and tabix throughout; only the network is faked, by a
local HTTP server holding stand-in gnomAD sites VCFs.
"""

import csv
import dataclasses
import gzip
import hashlib
import json
import logging
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.disk_volumes import Volumes
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip, fast_bgzip_index_text
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import gnomad_sv, process_registry
from wgsextract_cli.core.dependencies import get_tool_path

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - fallback when pysam unavailable
    _pysam = None

_PYSAM_LOCK = threading.Lock()

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _install_guarded_fast_htslib(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any]:
    """Install fast_htslib_queries for real bcftools/tabix metadata queries,
    filtering pid <= 0 at terminate_trees first."""
    from wgsextract_cli.core import utils as core_utils

    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    for mod in list(sys.modules.values()):
        if getattr(mod, "terminate_trees", None) is real_terminate:
            monkeypatch.setattr(mod, "terminate_trees", _safe_terminate)

    allowed_exes: set[Path] = set()
    for tool_name in ("bcftools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and Path(configured).is_file():
            with suppress(OSError):
                allowed_exes.add(Path(configured).resolve())
    if not allowed_exes:
        return real_terminate, _safe_terminate

    real_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            not isinstance(cmd, (list, tuple))
            or len(cmd) < 2
            or kwargs.get("shell")
            or "--version" in cmd[1:]
        ):
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        exe = str(cmd[0])
        if not Path(exe).is_absolute() and kwargs.get("env") is not None:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        resolved = shutil.which(exe) if "/" not in exe and "\\" not in exe else exe
        if not resolved:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        try:
            exe_path = Path(resolved).resolve()
        except OSError:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        if exe_path not in allowed_exes:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        # Read-only `tabix -H <path>` header query via libhts (pysam).
        if (
            _pysam is not None
            and exe_path.stem.lower() == "tabix"
            and len(cmd) == 3
            and str(cmd[1]) == "-H"
            and kwargs.get("stdin") in (None, subprocess.DEVNULL)
            and (
                kwargs.get("cwd") is None
                or Path(kwargs["cwd"]).resolve() == Path.cwd().resolve()
            )
        ):
            target = str(cmd[2])
            if Path(target).is_file() and Path(f"{target}.tbi").is_file():
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        with _pysam.TabixFile(target) as tbx:
                            header_text = "".join(f"{line}\n" for line in tbx.header)
                    except (OSError, ValueError):
                        header_text = None
                    finally:
                        _pysam.set_verbosity(prev)
                if header_text is not None:
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        header_text,
                        text=text,
                        fallback_stream=None,
                    )
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stderr_target = None
                    err_stream, err_data = _deliver_stream(
                        stderr_target, "", text=text, fallback_stream=None
                    )
                    return _CompletedProcess(
                        [str(p) for p in cmd],
                        0,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return fast_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)
    return real_terminate, _safe_terminate


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real_terminate, safe_terminate = _install_guarded_fast_htslib(monkeypatch)
    try:
        yield
    finally:
        for mod_name, mod in list(sys.modules.items()):
            if (
                mod is not None
                and (
                    mod_name == "wgsextract_cli"
                    or mod_name.startswith("wgsextract_cli.")
                )
                and getattr(mod, "terminate_trees", None) is safe_terminate
            ):
                mod.terminate_trees = real_terminate  # type: ignore[attr-defined]


CHR1 = 248956422  # GRCh38, so the VCFs are recognised as hg38

_SR_HEADER = f"""##fileformat=VCFv4.2
##contig=<ID=chr1,length={CHR1}>
##FILTER=<ID=PASS,Description="All filters passed">
##FILTER=<ID=HIGH_NCR,Description="High no-call rate">
##FILTER=<ID=MULTIALLELIC,Description="Multiallelic site">
##ALT=<ID=DEL,Description="Deletion">
##INFO=<ID=SVTYPE,Number=1,Type=String,Description="t">
##INFO=<ID=END,Number=1,Type=Integer,Description="t">
##INFO=<ID=SVLEN,Number=1,Type=Integer,Description="t">
##INFO=<ID=AF,Number=A,Type=Float,Description="t">
##INFO=<ID=GRPMAX_AF,Number=1,Type=Float,Description="t">
##INFO=<ID=CN_NONREF_FREQ,Number=1,Type=Float,Description="t">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
"""
# A common deletion, a rare insertion, a duplication, an inversion, a
# multi-allelic CNV (carrier frequency only), a filtered deletion and a
# breakend; the last two are left out of the table.
_SR_RECORDS = [
    # gnomAD lists some SVs twice at the same breakpoints, once rare.
    "chr1\t10000\tgDELdup\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=12000;SVLEN=2000;AF=0.00002;GRPMAX_AF=0.0001",
    "chr1\t10000\tgDEL\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=12000;SVLEN=2000;AF=0.3;GRPMAX_AF=0.5",
    "chr1\t20000\tgINS\tN\t<INS:ME:ALU>\t.\tPASS\tSVTYPE=INS;END=20001;SVLEN=300;AF=0.0004;GRPMAX_AF=0.002",
    "chr1\t30000\tgDUP\tN\t<DUP>\t.\tPASS\tSVTYPE=DUP;END=30400;SVLEN=400;AF=0.005;GRPMAX_AF=0.02",
    "chr1\t40000\tgINV\tN\t<INV>\t.\tPASS\tSVTYPE=INV;END=45000;SVLEN=5000;AF=0.02;GRPMAX_AF=0.03",
    "chr1\t60000\tgCNV\tN\t<CNV>\t.\tMULTIALLELIC\tSVTYPE=CNV;END=80000;SVLEN=20000;CN_NONREF_FREQ=0.4",
    "chr1\t90000\tgBAD\tN\t<DEL>\t.\tHIGH_NCR\tSVTYPE=DEL;END=91000;SVLEN=1000;AF=0.9;GRPMAX_AF=0.9",
    "chr1\t95000\tgBND\tN\t<BND>\t.\tPASS\tSVTYPE=BND;END=95000;SVLEN=-1;AF=0.1;GRPMAX_AF=0.1",
]

_CALLS_HEADER = f"""##fileformat=VCFv4.2
##contig=<ID=chr1,length={CHR1}>
##INFO=<ID=SVTYPE,Number=1,Type=String,Description="t">
##INFO=<ID=END,Number=1,Type=Integer,Description="t">
##INFO=<ID=SVLEN,Number=1,Type=Integer,Description="t">
##INFO=<ID=CHR2,Number=1,Type=String,Description="t">
##FORMAT=<ID=GT,Number=1,Type=String,Description="t">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002
"""
# Delly-style symbolic calls with imprecise breakpoints.
_CALLS = [
    "chr1\t10100\tdel_common\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=12050;SVLEN=-1950\tGT\t1/1",
    # Overlaps the common deletion by less than half of its own length.
    "chr1\t11500\tdel_novel\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=16000;SVLEN=-4500\tGT\t0/1",
    "chr1\t20150\tins_rare\tN\t<INS>\t.\tPASS\tSVTYPE=INS;END=20150;SVLEN=310\tGT\t0/1",
    "chr1\t29950\tdup_low\tN\t<DUP>\t.\tPASS\tSVTYPE=DUP;END=30420;SVLEN=470\tGT\t0/1",
    "chr1\t40500\tinv_common\tN\t<INV>\t.\tPASS\tSVTYPE=INV;END=44000;SVLEN=3500\tGT\t0/1",
    "chr1\t65000\tcnv_common\tN\t<CN0>\t.\tPASS\tSVTYPE=CNV;END=78000;SVLEN=13000\tGT\t1/1",
    "chr1\t90100\tdel_filtered_in_gnomad\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=91000;SVLEN=-900\tGT\t0/1",
    "chr1\t95000\tbnd\tN\tN]chr2:100]\t.\tPASS\tSVTYPE=BND;CHR2=chr2\tGT\t0/1",
    "chr1\t99000\tsnv\tA\tG\t.\tPASS\t.\tGT\t0/1",
]


def _bgzip_vcf(path: Path, text: str) -> Path:
    return Path(fast_bgzip_index_text(path, text))


def _bgzip_tabix_tsv(path: Path, text: str) -> Path:
    if _pysam is not None:
        fast_bgzip(path, text)
        with _PYSAM_LOCK:
            _pysam.tabix_index(str(path), seq_col=0, start_col=1, end_col=2, force=True)
        return path
    plain = path.with_suffix("")
    plain.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["bgzip", "-f", str(plain)], check=True)
    subprocess.run(["tabix", "-s1", "-b2", "-e3", str(path)], check=True)
    return path


def _sites_vcf_bytes(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    text = _SR_HEADER + "\n".join(_SR_RECORDS) + "\n"
    cache_dir = shared_basetemp_cache(tmp_path_factory, "sv-frequency")
    template = atomic_fixture_cache(
        cache_dir,
        b"sites-vcf:" + text.encode("utf-8"),
        source_files=(Path(__file__),),
        tools=("bgzip", "tabix"),
        names=("sv.sites.vcf.gz",),
        build=lambda d: _bgzip_vcf(d / "sv.sites.vcf.gz", text),
    )
    return (template / "sv.sites.vcf.gz").read_bytes()


@pytest.fixture
def gnomad_server(monkeypatch, tmp_path_factory):
    """Serve a stand-in gnomAD-SV v4.1 sites VCF, pinned to its digest."""
    data = _sites_vcf_bytes(tmp_path_factory)
    with serving(files={"sv.sites.vcf.gz": data}) as server:
        cat = gnomad_sv.CATALOGUES["sr", "hg38"]
        source = gnomad_sv.SourceFile(
            server.url_for("sv.sites.vcf.gz"),
            hashlib.sha256(data).hexdigest(),
            len(data),
        )
        pinned = dataclasses.replace(cat, files=(source,))
        monkeypatch.setitem(gnomad_sv.CATALOGUES, ("sr", "hg38"), pinned)
        yield server


@pytest.fixture
def library(monkeypatch, tmp_path, tmp_path_factory):
    data = _sites_vcf_bytes(tmp_path_factory)
    digest = hashlib.sha256(data).hexdigest()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "sv-frequency")

    def _build_lib(staging: Path) -> None:
        lib = staging / "lib"
        lib.mkdir()
        with serving(files={"sv.sites.vcf.gz": data}) as server:
            cat = gnomad_sv.CATALOGUES["sr", "hg38"]
            source = gnomad_sv.SourceFile(
                server.url_for("sv.sites.vcf.gz"),
                digest,
                len(data),
            )
            pinned = dataclasses.replace(cat, files=(source,))
            prev = gnomad_sv.CATALOGUES["sr", "hg38"]
            gnomad_sv.CATALOGUES["sr", "hg38"] = pinned
            try:
                api.data.get(
                    api.DataGetParams(dataset="gnomad-sv", ref=lib, build="hg38")
                )
            finally:
                gnomad_sv.CATALOGUES["sr", "hg38"] = prev

    template = atomic_fixture_cache(
        cache_dir,
        b"library:" + digest.encode("ascii"),
        source_files=(Path(__file__),),
        tools=("bcftools", "bgzip", "tabix"),
        names=("lib",),
        build=_build_lib,
    )
    cat = gnomad_sv.CATALOGUES["sr", "hg38"]
    pinned = dataclasses.replace(
        cat,
        files=(
            gnomad_sv.SourceFile("http://127.0.0.1/sv.sites.vcf.gz", digest, len(data)),
        ),
    )
    monkeypatch.setitem(gnomad_sv.CATALOGUES, ("sr", "hg38"), pinned)
    lib = tmp_path / "lib"
    shutil.copytree(template / "lib", lib, copy_function=shutil.copy2)
    return lib


@pytest.fixture
def calls(tmp_path, tmp_path_factory):
    text = _CALLS_HEADER + "\n".join(_CALLS) + "\n"
    cache_dir = shared_basetemp_cache(tmp_path_factory, "sv-frequency")
    template = atomic_fixture_cache(
        cache_dir,
        b"calls:" + text.encode("utf-8"),
        source_files=(Path(__file__),),
        tools=("bgzip", "tabix"),
        names=("sv.vcf.gz", "sv.vcf.gz.tbi"),
        build=lambda d: _bgzip_vcf(d / "sv.vcf.gz", text),
    )
    dst = tmp_path / "sv.vcf.gz"
    shutil.copy2(template / "sv.vcf.gz", dst)
    shutil.copy2(template / "sv.vcf.gz.tbi", tmp_path / "sv.vcf.gz.tbi")
    return dst


def _records(vcf):
    records = {}
    if _pysam is not None:
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(str(vcf)) as vf:
                    for rec in vf:
                        fields = str(rec).rstrip("\n").split("\t")
                        ident, info = fields[2], fields[7]
                        records[ident] = dict(
                            item.partition("=")[::2]
                            for item in info.split(";")
                            if info != "."
                        )
                return records
            finally:
                _pysam.set_verbosity(prev)
    out = subprocess.run(
        ["bcftools", "query", "-f", "%ID\t%INFO\n", str(vcf)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    for line in out.splitlines():
        ident, info = line.split("\t")
        records[ident] = dict(
            item.partition("=")[::2] for item in info.split(";") if info != "."
        )
    return records


def _vcf_header(vcf) -> str:
    if _pysam is not None:
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(str(vcf)) as vf:
                    return str(vf.header)
            finally:
                _pysam.set_verbosity(prev)
    return subprocess.run(
        ["bcftools", "view", "-h", str(vcf)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def _output(result, role):
    return next(o.path for o in result.outputs if o.role == role)


def _sv_freq(vcf, lib, outdir, **params):
    return api.annotate.gnomad_sv(
        api.AnnotateGnomadSvParams(input=vcf, ref=lib, outdir=outdir, **params)
    )


def test_ref_gnomad_sv_keeps_pass_svs_with_a_frequency(library):
    table = library / "gnomad-sv" / "gnomad_sv_v4.1_hg38.tsv.gz"
    with gzip.open(table, "rt", encoding="utf-8") as stream:
        rows = [line.split("\t") for line in stream if not line.startswith("#")]

    assert [r[7].strip() for r in rows] == [
        "gDELdup",
        "gDEL",
        "gINS",
        "gDUP",
        "gINV",
        "gCNV",
    ]
    cnv = rows[-1]
    assert cnv[3] == "CNV" and cnv[5] == "0.4"  # the carrier frequency
    assert (library / "gnomad-sv" / f"{table.name}.tbi").is_file()


def test_resume_rebuilds_a_shortened_gnomad_sv_part(gnomad_server, tmp_path):
    cat = gnomad_sv.CATALOGUES["sr", "hg38"]
    base = gnomad_sv.folder(str(tmp_path))
    blocked = base / f".{cat.table}.partial"
    blocked.mkdir(parents=True)
    with pytest.raises(OSError):
        gnomad_sv.install(str(tmp_path), cat)
    blocked.rmdir()

    _, part, _, _ = next(gnomad_sv.part_paths(base, cat))
    with gzip.open(part, "rt", encoding="utf-8") as stream:
        rows = stream.readlines()
    fast_bgzip(part, "".join(rows[:-1]))
    table = gnomad_sv.install(str(tmp_path), cat)
    with gzip.open(table, "rt", encoding="utf-8") as stream:
        assert [line for line in stream if not line.startswith("#")] == rows


def test_ref_gnomad_sv_refuses_a_download_that_does_not_match_its_pin(
    gnomad_server, monkeypatch, tmp_path
):
    cat = gnomad_sv.CATALOGUES["sr", "hg38"]
    wrong = dataclasses.replace(cat.files[0], sha256="0" * 64)
    monkeypatch.setitem(
        gnomad_sv.CATALOGUES, ("sr", "hg38"), dataclasses.replace(cat, files=(wrong,))
    )
    result = api.data.get(
        api.DataGetParams(dataset="gnomad-sv", ref=tmp_path, build="hg38"), check=False
    )

    assert result.status == "failed"
    assert not (tmp_path / "gnomad-sv" / cat.table).exists()


def test_ref_gnomad_sv_checks_disk_space_first(gnomad_server, monkeypatch, tmp_path):
    volumes = Volumes(monkeypatch)
    volumes.free[tmp_path] = 0.1  # GiB; the table alone needs 0.5 GB
    result = api.data.get(
        api.DataGetParams(dataset="gnomad-sv", ref=tmp_path, build="hg38"), check=False
    )

    assert result.status == "failed"
    assert "GB free" in result.error.message
    assert not gnomad_server.gets()


def test_ref_gnomad_sv_deletes(library):
    folder = library / "gnomad-sv"
    assert list(folder.glob("manifests/gnomad_sv_*.manifest.json"))
    api.data.remove(
        api.DataRemoveParams(dataset="gnomad-sv", ref=library, build="hg38")
    )

    assert not list(folder.glob("gnomad_sv_*"))
    # PR #1581 review: the install's manifest in manifests/ was left behind.
    assert not list(folder.glob("manifests/gnomad_sv_*"))


def test_ref_status_reports_an_unfinished_install_as_not_installed(library):
    def gnomad(lib):
        return api.ref.status(api.RefStatusParams(ref=lib)).details["gnomadSv"]

    assert gnomad(library)["sr_hg38"] is True
    # #688 review: a table left without its index counted as installed.
    (library / "gnomad-sv" / "gnomad_sv_v4.1_hg38.tsv.gz.tbi").unlink()
    assert gnomad(library)["sr_hg38"] is False


def test_sv_calls_get_their_population_frequency(library, calls, tmp_path):
    result = _sv_freq(calls, library, tmp_path / "out")
    records = _records(_output(result, "annotated_vcf"))

    common = records["del_common"]
    assert common["SV_AF"] == "0.3" and common["SV_POPMAX_AF"] == "0.5"
    # The common record, not its rare twin (HG002 validation: chr1:184845609).
    assert common["SV_AF_ID"] == "gDEL" and common["SV_FREQ"] == "common"
    assert "SV_COMMON" in common
    assert common["SV_AF_SOURCE"] == "gnomAD-SV_v4.1"
    assert records["ins_rare"]["SV_FREQ"] == "rare"
    assert "SV_COMMON" not in records["ins_rare"]
    assert records["dup_low"]["SV_FREQ"] == "low"
    assert records["inv_common"]["SV_AF_ID"] == "gINV"
    assert records["cnv_common"]["SV_FREQ"] == "novel"
    assert "SV_AF" not in records["cnv_common"]
    # Too little reciprocal overlap; and gnomAD's own filtered site doesn't count.
    assert records["del_novel"]["SV_FREQ"] == "novel"
    assert records["del_filtered_in_gnomad"]["SV_FREQ"] == "novel"
    # Breakends and small variants are left as they were.
    assert "SV_FREQ" not in records["bnd"] and "SV_FREQ" not in records["snv"]

    assert result.metrics["svs"] == 7
    assert result.metrics["sv_matched"] == 4
    assert result.metrics["sv_common"] == 2 and result.metrics["sv_novel"] == 3
    with open(
        _output(result, "sv_frequencies"), encoding="utf-8", newline=""
    ) as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    assert {r["id"]: r["sv_freq"] for r in rows}["ins_rare"] == "rare"
    assert len(rows) == 7


def test_a_stricter_overlap_leaves_imprecise_calls_unmatched(library, calls, tmp_path):
    result = _sv_freq(calls, library, tmp_path / "out", min_overlap=0.95)
    records = _records(_output(result, "annotated_vcf"))

    assert records["inv_common"]["SV_FREQ"] == "novel"  # 70% overlap
    assert records["del_common"]["SV_FREQ"] == "common"  # 95%


def test_sequence_resolved_long_read_calls_match(library, tmp_path):
    """Sniffles/pbsv and benchmark VCFs spell SVs out as sequence, often with
    no SVTYPE. Sequence alone does not establish that an insertion is the
    catalogue's duplication."""
    deletion = "A" * 1951
    vcf = _bgzip_vcf(
        tmp_path / "seq.vcf.gz",
        _CALLS_HEADER
        + f"chr1\t10050\tseq_del\t{deletion}\tA\t.\tPASS\t.\tGT\t0/1\n"
        + f"chr1\t20100\tseq_ins\tA\tA{'C' * 290}\t.\tPASS\t.\tGT\t1/1\n"
        + f"chr1\t30010\tins_dup\tA\tA{'G' * 390}\t.\tPASS\tSVTYPE=INS\tGT\t0/1\n",
    )
    records = _records(_output(_sv_freq(vcf, library, tmp_path / "o"), "annotated_vcf"))

    assert records["seq_del"]["SV_AF_ID"] == "gDEL"
    assert records["seq_ins"]["SV_AF_ID"] == "gINS"
    assert records["ins_dup"]["SV_FREQ"] == "novel"
    assert "SV_AF" not in records["ins_dup"]


def test_issue_847_opposite_cnv_frequency_and_unproven_ins_dup_equivalence(
    library, tmp_path, caplog
):
    """Pooled gain/loss carriers and nearby DUPs are not allele frequencies."""
    vcf = _bgzip_vcf(
        tmp_path / "direction.vcf.gz",
        _CALLS_HEADER
        + "\n".join(
            [
                "chr1\t10100\tsame_del\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=12050\tGT\t0/1",
                "chr1\t10100\topposite_dup\tN\t<DUP>\t.\tPASS\tSVTYPE=DUP;END=12050\tGT\t0/1",
                "chr1\t20150\tsame_ins_unknown_sequence\tN\t<INS>\t.\tPASS\tSVTYPE=INS;SVLEN=310\tGT\t0/1",
                "chr1\t20150\tdup_not_ins\tN\t<DUP>\t.\tPASS\tSVTYPE=DUP;END=20460\tGT\t0/1",
                "chr1\t30000\tins_not_dup\tN\t<INS>\t.\tPASS\tSVTYPE=INS;SVLEN=400\tGT\t0/1",
                "chr1\t30000\tsame_dup\tN\t<DUP>\t.\tPASS\tSVTYPE=DUP;END=30400\tGT\t0/1",
                "chr1\t65000\tloss_from_pooled\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=78000\tGT\t0/1",
                "chr1\t65000\tgain_from_pooled\tN\t<DUP>\t.\tPASS\tSVTYPE=DUP;END=78000\tGT\t0/1",
                "chr1\t65000\tgeneric_cnv\tN\t<CNV>\t.\tPASS\tSVTYPE=CNV;END=78000\tGT\t0/1",
            ]
        )
        + "\n",
    )
    caplog.set_level(logging.INFO)
    folder = tmp_path / "out"
    result = _sv_freq(vcf, library, folder)
    records = _records(_output(result, "annotated_vcf"))
    for ident, af, catalogue_id in [
        ("same_del", "0.3", "gDEL"),
        ("same_dup", "0.005", "gDUP"),
        ("same_ins_unknown_sequence", "0.0004", "gINS"),
    ]:
        assert records[ident]["SV_AF"] == af
        assert records[ident]["SV_AF_ID"] == catalogue_id
        assert records[ident]["SV_AF_SOURCE"] == "gnomAD-SV_v4.1"
    unmatched = {
        "opposite_dup",
        "dup_not_ins",
        "ins_not_dup",
        "loss_from_pooled",
        "gain_from_pooled",
        "generic_cnv",
    }
    for ident in unmatched:
        assert records[ident]["SV_FREQ"] == "novel"
        assert (
            not {"SV_AF", "SV_POPMAX_AF", "SV_AF_ID", "SV_AF_SOURCE", "SV_COMMON"}
            & records[ident].keys()
        )
    with open(
        _output(result, "sv_frequencies"), encoding="utf-8", newline=""
    ) as stream:
        rows = {r["id"]: r for r in csv.DictReader(stream, delimiter="\t")}
    assert all(
        rows[ident]["sv_af"] == "" and rows[ident]["sv_af_source"] == ""
        for ident in unmatched
    )
    assert "no eligible same-type match" in caplog.text
    assert "CNVs are unassessed" in caplog.text
    report = api.report.make(api.ReportMakeParams(workspace=folder))
    document = json.loads(
        Path(_output(report, "report_json")).read_text(encoding="utf-8")
    )
    summary = document["sections"]["structural_variants"]["summary"]
    assert "no eligible same-type match" in summary
    assert "CNVs are unassessed" in summary
    assert "not in gnomAD" not in summary
    headers = _vcf_header(_output(result, "annotated_vcf"))
    freq_header = next(
        line for line in headers.splitlines() if line.startswith("##INFO=<ID=SV_FREQ,")
    )
    assert (
        "no eligible same-type match" in freq_header
        and "CNVs are unassessed" in freq_header
    )


def _bare_table(path, source, build):
    return _bgzip_tabix_tsv(
        path,
        f"##source={source}\n##build={build}\n"
        "#CHROM\tPOS\tEND\tSVTYPE\tSVLEN\tAF\tPOPMAX_AF\tID\n"
        "1\t10000\t12000\tDEL\t2000\t0.2\t0.3\tbareDEL\n"
        # No one carries it (#618: gnomAD-LR lists such sites): not a match.
        "1\t20100\t20100\tINS\t300\t0\t0\tnobody\n",
    )


def test_a_table_with_bare_contig_names_matches_chr_named_calls(calls, tmp_path):
    table = _bare_table(tmp_path / "bare.tsv.gz", "custom-SV", "hg38")
    result = _sv_freq(calls, None, tmp_path / "o", gnomad_sv_file=table)
    records = _records(_output(result, "annotated_vcf"))

    assert records["del_common"]["SV_AF_SOURCE"] == "custom-SV"
    assert records["del_common"]["SV_AF"] == "0.2"
    assert records["ins_rare"]["SV_FREQ"] == "novel"


@pytest.mark.parametrize("chrom", ["M", "MT"])
def test_1925_frequency_keeps_chrmt_distinct_from_chrm(tmp_path, chrom):
    vcf = _bgzip_vcf(
        tmp_path / "sv.vcf.gz",
        _CALLS_HEADER.replace("#CHROM", f"##contig=<ID={chrom},length=16569>\n#CHROM")
        + _CALLS[0].replace("chr1\t", f"{chrom}\t", 1)
        + "\n",
    )
    compressed = _bgzip_tabix_tsv(
        tmp_path / "mt.tsv.gz",
        "##source=custom-SV\n##build=hg38\n"
        "#CHROM\tPOS\tEND\tSVTYPE\tSVLEN\tAF\tPOPMAX_AF\tID\n"
        "chrM\t10000\t12000\tDEL\t2000\t0.001\t0.001\tchrm\n"
        "chrMT\t10000\t12000\tDEL\t2000\t0.2\t0.3\tchrmt\n",
    )
    result = _sv_freq(vcf, None, tmp_path / "out", gnomad_sv_file=compressed)
    records = _records(_output(result, "annotated_vcf"))
    assert records["del_common"]["SV_AF"] == "0.2"


def test_a_table_for_another_build_is_refused(library, calls, tmp_path):
    """#688 review: a GRCh37 gnomAD-SV v2.1 table silently annotated GRCh38
    calls with GRCh37 coordinates' frequencies."""
    table = _bare_table(tmp_path / "v2.tsv.gz", "gnomAD-SV_v2.1", "hg19")
    result = api.annotate.gnomad_sv(
        api.AnnotateGnomadSvParams(
            input=calls, ref=library, outdir=tmp_path / "o", gnomad_sv_file=table
        ),
        check=False,
    )

    assert result.status == "failed"
    assert "hg19" in result.error.message and "hg38" in result.error.message
    assert not (tmp_path / "o" / "sv_freq_annotated.vcf.gz").exists()


def test_a_changed_table_is_not_used(library, calls, tmp_path):
    table = library / "gnomad-sv" / "gnomad_sv_v4.1_hg38.tsv.gz"
    table.write_bytes(table.read_bytes() + b"\0")
    result = api.annotate.gnomad_sv(
        api.AnnotateGnomadSvParams(input=calls, ref=library, outdir=tmp_path / "o"),
        check=False,
    )

    assert result.status == "failed"
    assert "data get gnomad-sv" in result.error.message


def test_vcf_table_and_report_show_sv_frequencies(library, calls, tmp_path):
    folder = tmp_path / "sample"
    result = _sv_freq(calls, library, folder)
    vcf = _output(result, "annotated_vcf")
    table = api.vcf.export(api.VcfExportParams(input=vcf, outdir=folder))
    with open(_output(table, "variant_table"), encoding="utf-8", newline="") as stream:
        rows = {
            r["pos"]: r
            for r in csv.DictReader(
                (line for line in stream if not line.startswith("##")),
                delimiter="\t",
            )
        }
    assert rows["10100"]["sv_freq"] == "common" and rows["10100"]["sv_af"] == "0.3"
    assert rows["99000"]["sv_freq"] == ""

    report = api.report.make(api.ReportMakeParams(workspace=folder))
    document = json.loads(
        Path(_output(report, "report_json")).read_text(encoding="utf-8")
    )
    section = document["sections"]["structural_variants"]
    assert section["status"] == "ok"
    assert [f["value"] for f in section["findings"]] == ["rare (AF < 0.001)"]
    assert section["findings"][0]["label"].startswith("INS chr1:20150")
    assert section["counts"]["common"] == 2 and section["counts"]["novel"] == 3


@pytest.mark.parametrize("end", ["inf", "-inf"])
def test_nonfinite_sv_end_falls_back_to_length(end):
    from wgsextract_cli.core.sv_frequency import call_from_record

    call = call_from_record(100, "N", "<DEL>", {"END": end, "SVLEN": "-200"})
    assert call is not None and call.end == 300


def test_catalogue_parse_error_closes_and_reaps_query(monkeypatch):
    from wgsextract_cli.core import sv_frequency
    from wgsextract_cli.core.utils import popen

    processes = []

    def metadata(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, "1\n" if "-l" in command else "")

    def query(*args, **kwargs):
        process = popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('1\\t100\\tbad\\tDEL\\t200\\t0.1\\t.\\tbad\\n' * 100000)",
            ],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(sv_frequency, "run_command", metadata)
    monkeypatch.setattr(sv_frequency, "popen", query)
    try:
        table = sv_frequency.SitesTable("custom.tsv.gz")
        with pytest.raises(ValueError):
            table.best(
                "1", sv_frequency.SvCall("DEL", 100, 300, 200), sv_frequency.MatchRule()
            )
        assert processes[0].poll() is not None
        assert processes[0].stdout.closed
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()


def test_tied_catalogue_coordinates_allow_missing_sv_length(tmp_path):
    from wgsextract_cli.core.sv_frequency import MatchRule, SitesTable, SvCall

    path = _bgzip_tabix_tsv(
        tmp_path / "ties.tsv.gz",
        "#CHROM\tPOS\tEND\tSVTYPE\tSVLEN\tAF\tPOPMAX_AF\tID\n1\t100\t100\tINS\t.\t0.1\t.\tunknown\n1\t100\t100\tINS\t300\t0.2\t.\tknown\n",
    )
    match = SitesTable(str(path)).best("1", SvCall("INS", 100, 100, 300), MatchRule())
    assert match is not None and match.af == 0.2


def test_tied_catalogue_matches_preserve_complete_tuple_order(tmp_path):
    from wgsextract_cli.core.sv_frequency import MatchRule, SitesTable, SvCall

    path = _bgzip_tabix_tsv(
        tmp_path / "ties.tsv.gz",
        "#CHROM\tPOS\tEND\tSVTYPE\tSVLEN\tAF\tPOPMAX_AF\tID\n"
        "1\t100\t100\tINS\t900\t0.00001\t0.00002\tidA\n"
        "1\t100\t100\tINS\t300\t0.00001\t0.00004\tidB\n",
    )
    match = SitesTable(str(path)).best("1", SvCall("INS", 100, 100, None), MatchRule())
    assert match is not None
    assert (match.id, match.popmax_af) == ("idB", 0.00004)
