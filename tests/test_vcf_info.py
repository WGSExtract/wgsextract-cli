"""Tests for layered VCF reference detection, `inspect` on VCF/gVCF/BCF, `qc vcf --engine variantqc`, and `qc vcf --engine granite`."""

from __future__ import annotations

import errno
import gzip
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, write_fasta
from tests.server_helpers import _serve
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_bytes,
    install_cached_build_parser,
    run_cli_in_process,
)
from wgsextract_cli import api
from wgsextract_cli.api import (
    InspectParams,
    QcVcfParams,
    VcfCompressParams,
    VcfConvertParams,
    VcfIndexParams,
    VcfUnindexParams,
)
from wgsextract_cli.commands.qc import vcf_tools
from wgsextract_cli.core import dependency_checks, process_registry
from wgsextract_cli.core.alignment.splice import BGZF_EOF
from wgsextract_cli.core.atomic_output import (
    output_publication_scope,
    publication_lock,
    publish_new_output_set,
)
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.dependencies import (
    clear_tool_caches,
    find_discvrseq_jar,
    get_tool_path,
)
from wgsextract_cli.core.utils import MissingDependencyError, WGSExtractError
from wgsextract_cli.core.variant_files import calculate_bam_md5
from wgsextract_cli.core.vcf_reference import DIAGNOSTIC_RSIDS, identify_vcf_reference

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()


def _executable_stem(program: str) -> str:
    name = Path(program).name.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _env_allows_intercept(executable: object, env: Any) -> bool:
    if not isinstance(executable, str) or "\x00" in executable:
        return False
    if env is None:
        return True
    if not isinstance(env, Mapping):
        return False
    for key, value in env.items():
        if (
            not isinstance(key, str)
            or not isinstance(value, str)
            or "\x00" in key
            or "\x00" in value
        ):
            return False
    if os.name == "nt":
        path_env = next((v for k, v in env.items() if k.upper() == "PATH"), None)
    else:
        path_env = env.get("PATH")
    if not os.path.isabs(executable) and path_env != os.environ.get("PATH"):
        return False
    return True


def _completed_in_process(
    cmd_list: list[str],
    code: int,
    stdout_text: str,
    stderr_text: str,
    kwargs: Mapping[str, Any],
) -> _CompletedProcess:
    text = bool(kwargs.get("text") or kwargs.get("encoding"))
    stdout_target = kwargs.get("stdout")
    stderr_target = kwargs.get("stderr")
    if stderr_target == subprocess.STDOUT:
        stdout_text += stderr_text
        stderr_text = ""
        stderr_target = None
    out_stream, out_data = _deliver_stream(
        stdout_target,
        stdout_text,
        text=text,
        fallback_stream=None,
    )
    err_stream, err_data = _deliver_stream(
        stderr_target,
        stderr_text,
        text=text,
        fallback_stream=None,
    )
    proc = _CompletedProcess(
        cmd_list,
        code,
        out_stream,
        err_stream,
        stdout_data=out_data,
        stderr_data=err_data,
    )
    proc.pid = -1
    return proc


@pytest.fixture(autouse=True)
def _fast_vcf_info_runtime(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Reuse cached CLI parser and accelerate safe read-only htslib/tabix calls."""
    install_cached_build_parser(monkeypatch)
    real_terminate_trees = process_registry.terminate_trees

    def _safe_terminate_trees(processes: Sequence[Any]) -> None:
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid <= 0:
                if hasattr(proc, "terminate"):
                    proc.terminate()
                continue
            real.append(proc)
        if real:
            real_terminate_trees(real)

    for module in list(sys.modules.values()):
        if (
            module is not None
            and getattr(module, "terminate_trees", None) is real_terminate_trees
        ):
            monkeypatch.setattr(module, "terminate_trees", _safe_terminate_trees)

    orig_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn
    if fast_spawn is not orig_spawn:
        # Keep real tabix execution when testing POSIX permission inheritance.
        allow_tabix = "1993" not in request.node.name

        def _guarded_spawn(
            self: process_registry.ProcessRegistry,
            name: str,
            cmd: Sequence[str],
            *,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            parts = [os.fspath(part) for part in cmd]
            if not parts or not _env_allows_intercept(parts[0], kwargs.get("env")):
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            exe_name = _executable_stem(parts[0])
            args = parts[1:]
            if exe_name not in ("bcftools", "tabix") or "--version" in args:
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            if exe_name == "tabix" and not allow_tabix:
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            if exe_name == "bcftools" and args[:1] == ["view"]:
                # Only intercept explicit --no-version header queries so
                # plain `bcftools view -h` keeps its version/command lines.
                if len(args) == 4 and args[1] == "-h" and args[2] == "--no-version":
                    return fast_spawn(
                        self,
                        name,
                        [parts[0], "view", "--no-version", "-h", args[3]],
                        factory=factory,
                        **kwargs,
                    )
                if not (
                    len(args) == 4 and args[1] == "--no-version" and args[2] == "-h"
                ):
                    return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            return fast_spawn(self, name, cmd, factory=factory, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)

    try:
        yield
    finally:
        for module in list(sys.modules.values()):
            if (
                module is not None
                and getattr(module, "terminate_trees", None) is _safe_terminate_trees
            ):
                module.__dict__["terminate_trees"] = real_terminate_trees


def _write_bgzf_vcf(plain: Path, dest: Path) -> Path:
    fast_bgzip_bytes(dest, plain.read_bytes())
    return dest


def _index_vcf_fast(vcf_gz: Path) -> None:
    if _pysam is not None:
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                _pysam.tabix_index(str(vcf_gz), preset="vcf", force=True)
                return
            finally:
                _pysam.set_verbosity(prev)
    subprocess.run(["tabix", "-p", "vcf", str(vcf_gz)], check=True)


def _read_vcf_text(path: Path) -> str:
    """Parse and format header + every record via libhts (pysam), falling back
    to ``bcftools view`` when pysam is unavailable."""
    if _pysam is not None:
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(str(path)) as vf:
                    header_text = str(vf.header)
                    records = [str(rec) for rec in vf]
                return header_text + "".join(records)
            finally:
                _pysam.set_verbosity(prev)
    return subprocess.run(
        ["bcftools", "view", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _write_vcf(path: Path, header_lines: list[str], records: list[str]) -> Path:
    text = "\n".join([*header_lines, *records]) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def test_vcf_contig_md5_matches_exact_catalog_model(tmp_path):
    """A VCF with a full ##contig sequence dictionary gets an exact model code and tag."""
    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "##contig=<ID=chrM,length=16569>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(header, encoding="utf-8")

    # ##contig MD5 matches the same algorithm as BAM @SQ lines.
    bam_header = "@SQ\tSN:chr1\tLN:248956422\n@SQ\tSN:chrM\tLN:16569\n"
    assert calculate_bam_md5(vcf, header=header) == calculate_bam_md5(
        vcf, header=bam_header
    )

    detection = identify_vcf_reference(vcf, header=header, allow_body_sampling=False)
    assert detection.major_build == "GRCh38"
    assert detection.build == "hg38"
    assert detection.naming == "Chr"
    assert detection.evidence == "header chr1 length"


def test_vcf_header_reference_filename_detects_major_build(tmp_path):
    vcf = _write_vcf(
        tmp_path / "ref_only.vcf",
        [
            "##fileformat=VCFv4.2",
            "##reference=file:///data/genomes/chm13v2.0.fa.gz",
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
        ],
        ["chr1\t100\t.\tA\tG\t50\tPASS\t."],
    )
    detection = identify_vcf_reference(vcf, allow_body_sampling=False)
    assert detection.major_build == "T2T CHM13"
    assert detection.build == "t2t"
    assert detection.evidence == "header reference"


@needs_tools("samtools")
def test_vcf_body_ref_fingerprinting_distinguishes_builds_without_headers(tmp_path):
    """A headerless, unannotated VCF (ID='.') is identified by REF-base agreement against installed FASTAs."""
    reflib = tmp_path / "reflib"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)

    # Distinct sequences for GRCh37 (hg19) vs GRCh38 (hg38) so REF alleles uniquely match GRCh38.
    seq37 = "ACGT" * 20  # 80 bp
    seq38 = "TGCA" * 20  # 80 bp (completely different base at every position)
    write_fasta(genomes / "hg19.fa", {"chr1": seq37})
    write_fasta(genomes / "hg38.fa", {"chr1": seq38})

    records = [
        f"chr1\t{pos}\t.\t{seq38[pos - 1]}\t{'A' if seq38[pos - 1] != 'A' else 'C'}\t50\tPASS\t."
        for pos in range(1, 26)
    ]
    vcf = _write_vcf(
        tmp_path / "stripped.vcf",
        ["##fileformat=VCFv4.2", "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"],
        records,
    )

    detection = identify_vcf_reference(vcf, ref_lib_dir=str(reflib))
    assert detection.major_build == "GRCh38"
    assert detection.build == "hg38"
    assert detection.naming == "Chr"
    assert detection.evidence.startswith("body REF match (25/25 vs GRCh38")


@pytest.mark.parametrize(
    ("target_build", "expected_major"), [("hg19", "GRCh37"), ("hg38", "GRCh38")]
)
def test_vcf_body_diagnostic_rsids_detect_major_build_without_fastas(
    tmp_path, target_build, expected_major
):
    """When no reference FASTAs are installed, diagnostic rsIDs in the VCF body identify GRCh37 vs GRCh38."""
    records = [
        f"chr{chrom}\t{positions[target_build]}\t{rsid}\tA\tG\t50\tPASS\t."
        for rsid, (chrom, positions) in list(DIAGNOSTIC_RSIDS.items())[:6]
    ]
    vcf = _write_vcf(
        tmp_path / f"rsids_{target_build}.vcf",
        ["##fileformat=VCFv4.2", "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"],
        records,
    )

    detection = identify_vcf_reference(vcf, ref_lib_dir=str(tmp_path / "empty_reflib"))
    assert detection.major_build == expected_major
    assert detection.build == target_build
    assert detection.evidence.startswith(f"body rsID match (6/6 vs {expected_major})")


@needs_tools("bcftools")
def test_1746_wrapped_bcftools_samples_bcf_with_dash_prefixed_name(
    tmp_path, monkeypatch
):
    records = [
        f"chr{chrom}\t{positions['hg19']}\t{rsid}\tA\tG\t50\tPASS\t."
        for rsid, (chrom, positions) in list(DIAGNOSTIC_RSIDS.items())[:6]
    ]
    contigs = dict.fromkeys(record.split("\t")[0] for record in records)
    header = [
        "##fileformat=VCFv4.2",
        *(f"##contig=<ID={chrom}>" for chrom in contigs),
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
    ]
    vcf = _write_vcf(tmp_path / "sample.vcf", header, records)
    bcftools = shutil.which("bcftools")
    assert bcftools is not None
    subprocess.run(
        [bcftools, "view", "-Ob", "-o", str(tmp_path / "-sample.bcf"), str(vcf)],
        check=True,
        timeout=10,
    )
    command = [
        sys.executable,
        "-c",
        "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))",
        bcftools,
    ]
    wrapper = (
        subprocess.list2cmdline(command)
        if sys.platform == "win32"
        else shlex.join(command)
    )
    from wgsextract_cli.core import vcf_reference

    monkeypatch.setattr(vcf_reference, "get_tool_path", lambda name: wrapper)
    monkeypatch.chdir(tmp_path)
    detection = identify_vcf_reference(
        "-sample.bcf", header="\n".join(header), ref_lib_dir=str(tmp_path / "empty")
    )
    assert detection.build == "hg19"
    assert detection.evidence.startswith("body rsID match")


def test_vcf_body_dbsnp_sqlite_detects_major_build(tmp_path):
    """An installed offline dbSNP SQLite index identifies non-diagnostic rsIDs in a headerless VCF."""
    reflib = tmp_path / "reflib"
    downloads = reflib / "downloads"
    downloads.mkdir(parents=True)
    db = downloads / "dbsnp_common_hg38.rsid.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE chroms (cid INTEGER PRIMARY KEY, name TEXT)")
    conn.execute(
        "CREATE TABLE rsids (rsid INTEGER PRIMARY KEY, cid INTEGER, pos INTEGER)"
    )
    conn.execute("INSERT INTO chroms VALUES (1, '1')")
    conn.executemany(
        "INSERT INTO rsids VALUES (?, 1, ?)",
        [(100001, 50000), (100002, 50100), (100003, 50200), (100004, 50300)],
    )
    conn.commit()
    conn.close()

    vcf = _write_vcf(
        tmp_path / "dbsnp_only.vcf",
        ["##fileformat=VCFv4.2", "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"],
        [
            "1\t50000\trs100001\tA\tG\t50\tPASS\t.",
            "1\t50100\trs100002\tC\tT\t50\tPASS\t.",
            "1\t50200\trs100003\tG\tA\t50\tPASS\t.",
            "1\t50300\trs100004\tT\tC\t50\tPASS\t.",
        ],
    )

    detection = identify_vcf_reference(vcf, ref_lib_dir=str(reflib))
    assert detection.major_build == "GRCh38"
    assert detection.naming == "Num"
    assert "body rsID match (4/4 vs GRCh38)" in detection.evidence


def test_vcf_body_coordinate_bounds_detects_grch37(tmp_path):
    vcf = _write_vcf(
        tmp_path / "bounds.vcf",
        ["##fileformat=VCFv4.2", "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"],
        ["chr1\t249100000\t.\tA\tG\t50\tPASS\t."],
    )
    detection = identify_vcf_reference(vcf, ref_lib_dir=str(tmp_path / "empty"))
    assert detection.major_build == "GRCh37"
    assert detection.build == "hg19"
    assert "body coordinate bounds" in detection.evidence


@needs_tools("bcftools", "bgzip", "tabix")
def test_vcf_info_reports_indexed_counts_samples_and_build(tmp_path):
    plain = _write_vcf(
        tmp_path / "sample.vcf",
        [
            "##fileformat=VCFv4.2",
            "##source=DeepVariant",
            "##contig=<ID=chr1,length=248956422>",
            "##contig=<ID=chrX,length=156040895>",
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tNA12878",
        ],
        [
            "chr1\t1000\trs1\tA\tG\t50\tPASS\t.\tGT\t0/1",
            "chr1\t2000\trs2\tC\tT\t60\tPASS\t.\tGT\t1/1",
            "chrX\t5000\trs3\tG\tA\t40\tPASS\t.\tGT\t0/1",
        ],
    )
    gz = _write_bgzf_vcf(plain, tmp_path / "sample.vcf.gz")
    _index_vcf_fast(gz)

    result = api.inspect.inspect(InspectParams(input=gz))
    assert result.details is not None
    assert result.details["reference_build"] == "GRCh38"
    assert result.details["samples"] == ["NA12878"]
    assert result.details["records"] == 3
    assert result.details["indexed"] is True
    assert result.details["file_content"] == "Auto, X"
    assert "GRCh38" in result.text
    assert "NA12878" in result.text
    assert "3 across 2 contigs" in result.text


@needs_tools("bcftools")
@pytest.mark.parametrize(
    ("engine", "tool", "key", "error"),
    [
        ("variantqc", "discvrseq", "discvrseq_jar", "DISCVRSeq JAR not found"),
        ("granite", "granite", "granite_executable", "granite executable not found"),
    ],
)
def test_qc_vcf_rejects_bad_configured_tool_even_with_path_fallback(
    tmp_path, monkeypatch, engine, tool, key, error
):
    vcf = _write_vcf(tmp_path / "sample.vcf", ["##fileformat=VCFv4.2"], [])
    python_tool(tmp_path, tool, "raise SystemExit('unexpected fallback tool')\n")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    missing = tmp_path / "missing"
    config = tmp_path / "config.toml"
    config.write_text(f"{key} = {json.dumps(str(missing))}\n", encoding="utf-8")
    with scoped_config(config):
        assert get_tool_path(tool)
        with pytest.raises(api.CommandFailed, match=error) as failed:
            api.qc.vcf(QcVcfParams(engine=engine, input=vcf))
        assert str(missing) in str(failed.value)


@needs_tools("bcftools")
@pytest.mark.parametrize(
    ("engine", "tool", "suffix"),
    [
        ("granite", "granite", "granite_qc.json"),
        ("variantqc", "discvrseq", "variantqc.html"),
    ],
)
def test_vcf_qc_requires_new_report_on_rerun(
    tmp_path, monkeypatch, engine, tool, suffix
):
    from wgsextract_cli.commands.qc import vcf_tools

    ref = write_fasta(tmp_path / "hg38.fa", {"chr1": "ACGT" * 25})
    vcf = _write_vcf(
        tmp_path / "sample.vcf",
        [
            "##fileformat=VCFv4.2",
            "##contig=<ID=chr1,length=248956422>",
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS",
        ],
        ["chr1\t10\t.\tC\tG\t50\tPASS\t.\tGT\t0/1"],
    )
    wrapper = python_tool(tmp_path, tool, "pass\n")
    monkeypatch.setattr(vcf_tools, "find_discvrseq_jar", lambda *_: None)
    monkeypatch.setattr(
        vcf_tools,
        "get_tool_path",
        lambda t: str(wrapper) if t == tool else get_tool_path(t),
    )
    report = tmp_path / f"sample.{suffix}"
    previous = '{"old": {"TiTv": 2}}' if engine == "granite" else "<html>old</html>"
    report.write_text(previous, encoding="utf-8")
    with pytest.raises(api.CommandFailed, match="produced no report"):
        api.qc.vcf(QcVcfParams(engine=engine, vcf_input=vcf, ref=ref, outdir=tmp_path))
    assert report.read_text(encoding="utf-8") == previous


@needs_tools("bcftools")
def test_vcf_variantqc_and_granite_qc_validate_optional_tools_and_run(
    tmp_path, monkeypatch
):
    """Both tools validate installation cleanly, then run and register their QC reports."""
    ref = write_fasta(tmp_path / "hg38.fa", {"chr1": "ACGT" * 25})
    vcf = _write_vcf(
        tmp_path / "sample.vcf",
        [
            "##fileformat=VCFv4.2",
            "##contig=<ID=chr1,length=248956422>",
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002",
        ],
        ["chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1"],
    )

    # Without discvrseq or granite on PATH/config, clear MissingDependencyError is raised.
    monkeypatch.setattr(
        "wgsextract_cli.commands.qc.vcf_tools.find_discvrseq_jar", lambda *_: None
    )
    monkeypatch.setattr(
        "wgsextract_cli.commands.qc.vcf_tools.get_tool_path",
        lambda t: None if t in ("discvrseq", "granite") else t,
    )
    with pytest.raises(api.CommandFailed, match="DISCVRSeq") as vqc_err:
        api.qc.vcf(
            QcVcfParams(engine="variantqc", vcf_input=vcf, ref=ref, outdir=tmp_path)
        )
    assert isinstance(vqc_err.value.__cause__, MissingDependencyError)
    with pytest.raises(api.CommandFailed, match="granite") as gqc_err:
        api.qc.vcf(QcVcfParams(engine="granite", vcf_input=vcf, outdir=tmp_path))
    assert isinstance(gqc_err.value.__cause__, MissingDependencyError)

    # Fake discvrseq wrapper writes the HTML report.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    discvrseq_exe = python_tool(
        fake_bin,
        "discvrseq",
        "import sys, pathlib\n"
        "assert sys.argv[1] == 'VariantQC'\n"
        "out = sys.argv[sys.argv.index('-O') + 1]\n"
        "pathlib.Path(out).write_text('<html><body>VariantQC OK</body></html>')\n",
    )
    granite_exe = python_tool(
        fake_bin,
        "granite",
        "import sys, json, pathlib\n"
        "assert sys.argv[1] == 'qcVCF'\n"
        "ped = json.loads(pathlib.Path(sys.argv[sys.argv.index('-p') + 1]).read_text())\n"
        "assert ped[0]['sample_name'] == 'HG002'\n"
        "assert '--ti_tv' in sys.argv and '--het_hom' in sys.argv\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        "pathlib.Path(out).write_text(json.dumps({'HG002': {'TiTv': 2.08, 'HetHom': 1.54}}))\n",
    )
    monkeypatch.setattr(
        "wgsextract_cli.commands.qc.vcf_tools.get_tool_path",
        lambda t: (
            str(discvrseq_exe)
            if t == "discvrseq"
            else str(granite_exe)
            if t == "granite"
            else t
        ),
    )
    monkeypatch.setattr(
        dependency_checks,
        "get_tool_path",
        lambda t: None if t in ("discvrseq", "granite") else get_tool_path(t),
    )

    resolved_discvrseq = discvrseq_exe.resolve()
    resolved_granite = granite_exe.resolve()
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _dispatch_fake_qc_tools(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        parts = [os.fspath(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if (
            parts
            and same_cwd
            and stdin in (None, subprocess.DEVNULL)
            and _env_allows_intercept(parts[0], kwargs.get("env"))
        ):
            try:
                resolved = Path(parts[0]).resolve()
            except OSError:
                resolved = None
            if resolved == resolved_discvrseq:
                assert parts[1] == "VariantQC"
                out = parts[parts.index("-O") + 1]
                Path(out).write_text(
                    "<html><body>VariantQC OK</body></html>", encoding="utf-8"
                )
                return _completed_in_process(parts, 0, "", "", kwargs)
            if resolved == resolved_granite:
                assert parts[1] == "qcVCF"
                ped = json.loads(
                    Path(parts[parts.index("-p") + 1]).read_text(encoding="utf-8")
                )
                assert ped[0]["sample_name"] == "HG002"
                assert "--ti_tv" in parts and "--het_hom" in parts
                out = parts[parts.index("-o") + 1]
                Path(out).write_text(
                    json.dumps({"HG002": {"TiTv": 2.08, "HetHom": 1.54}}),
                    encoding="utf-8",
                )
                return _completed_in_process(parts, 0, "", "", kwargs)
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(
        process_registry.ProcessRegistry, "spawn", _dispatch_fake_qc_tools
    )

    vqc_result = api.qc.vcf(
        QcVcfParams(engine="variantqc", vcf_input=vcf, ref=ref, outdir=tmp_path)
    )
    assert (tmp_path / "sample.variantqc.html").is_file()
    assert any(o.role == "variantqc_report" for o in vqc_result.outputs)

    # Multi-VCF VariantQC passes every selected VCF with -V.
    vcf2 = _write_vcf(
        tmp_path / "sample2.vcf",
        [
            "##fileformat=VCFv4.2",
            "##contig=<ID=chr1,length=248956422>",
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG003",
        ],
        ["chr1\t20\t.\tC\tT\t50\tPASS\t.\tGT\t0/1"],
    )
    multi_result = api.qc.vcf(
        QcVcfParams(
            engine="variantqc",
            vcf_input=vcf,
            extra_vcf=(vcf2,),
            ref=ref,
            outdir=tmp_path,
        )
    )
    assert multi_result.metrics["vcfs"] == 2
    assert any(o.role == "extra_vcf" for o in multi_result.inputs)

    gqc_result = api.qc.vcf(
        QcVcfParams(engine="granite", vcf_input=vcf, outdir=tmp_path)
    )
    assert (tmp_path / "sample.granite_qc.json").is_file()
    assert any(o.role == "granite_qc_json" for o in gqc_result.outputs)
    assert gqc_result.metrics["TiTv"] == 2.08
    assert "TiTv" in gqc_result.text


@pytest.mark.parametrize("payload", ['{"sample":', "null", "[]"])
def test_granite_rejects_unusable_report(tmp_path, payload):
    report = tmp_path / "sample.granite_qc.json"
    report.write_text(payload, encoding="utf-8")
    with pytest.raises(WGSExtractError, match="granite.*JSON"):
        vcf_tools._summarize_granite_json(report)


@needs_tools("bcftools")
def test_granite_failed_diploid_probe_is_not_all_haploid(tmp_path, monkeypatch):
    original = vcf_tools.run_command

    def run(cmd, **kwargs):
        if cmd[0] == "granite":
            return subprocess.CompletedProcess(
                cmd, 1, "", "not enough values to unpack: GT.split"
            )
        if "-e" in cmd:
            # The filtered file disappeared before the probe.
            return subprocess.CompletedProcess(cmd, 0)
        return original(cmd, **kwargs)

    monkeypatch.setattr(vcf_tools, "run_command", run)
    with pytest.raises(WGSExtractError, match="bcftools"):
        vcf_tools._run_granite_with_diploid_fallback(
            ["granite"], tmp_path / "input.vcf", tmp_path / "report.json", str(tmp_path)
        )


def test_variantqc_input_falls_back_only_when_tabix_fails(tmp_path, monkeypatch):
    """A VCF that changed while it was indexed stops VariantQC (an old TBI
    could pass as fresh); a tabix run that failed falls back to a copy."""
    from contextlib import ExitStack

    from wgsextract_cli.commands.qc import vcf_tools
    from wgsextract_cli.core.utils import WGSExtractError

    vcf = tmp_path / "sample.vcf.gz"
    vcf.write_bytes(b"")

    def changed(_vcf):
        raise WGSExtractError(f"VCF changed while indexing {vcf}; retry.")

    monkeypatch.setattr(vcf_tools, "ensure_vcf_indexed", changed)
    with ExitStack() as cleanup, pytest.raises(WGSExtractError, match="changed"):
        vcf_tools._variantqc_input(vcf, tmp_path, cleanup)

    def tabix_failed(_vcf):
        try:
            raise subprocess.CalledProcessError(1, "tabix")
        except subprocess.CalledProcessError as e:
            raise WGSExtractError("tabix failed") from e

    copies = []

    def copy(*args, **_kwargs):
        copies.append(args[0])
        out = tmp_path / "copy.vcf.gz"
        out.write_bytes(b"")
        Path(f"{out}.tbi").write_bytes(b"")
        return str(out)

    monkeypatch.setattr(vcf_tools, "ensure_vcf_indexed", tabix_failed)
    monkeypatch.setattr(vcf_tools, "indexed_sample_vcf", copy)
    with ExitStack() as cleanup:
        assert vcf_tools._variantqc_input(vcf, tmp_path, cleanup).endswith(
            "copy.vcf.gz"
        )
    assert copies == [str(vcf)]


def _real_java17() -> str | None:
    java = get_tool_path("java17")
    return java if java and Path(java).is_file() else None


# Found now, at collection: the autouse fixtures then hide the user's config
# and data folders, where DISCVRSeq or Java 17 may have been found.
# Short-circuit before probing optional Pixi java17 when discvrseq is absent.
_REAL_DISCVRSEQ_JAR = find_discvrseq_jar()


def _missing_real_discvrseq_tools() -> str:
    for tool in ("bgzip", "tabix", "samtools", "discvrseq"):
        if not get_tool_path(tool):
            return f"{tool} missing"
    if not get_tool_path("java17"):
        return "java17 missing"
    return ""


_MISSING_REAL_DISCVRSEQ = _missing_real_discvrseq_tools()
_REAL_JAVA17 = None if _MISSING_REAL_DISCVRSEQ else _real_java17()


@pytest.mark.skipif(bool(_MISSING_REAL_DISCVRSEQ), reason=_MISSING_REAL_DISCVRSEQ)
@pytest.mark.parametrize("index", ["none", "csi", "short-tbi"])
def test_vcf_variantqc_real_discvrseq_reads_any_indexed_bgzipped_vcf(
    tmp_path, monkeypatch, index
):
    """Real VariantQC on a .vcf.gz without the <vcf>.tbi GATK reads: it
    stopped with "An index is required but was not found" when the VCF had no
    index, only a CSI one, or a sample.vcf.tbi."""
    from wgsextract_cli.core.config import settings

    if _REAL_DISCVRSEQ_JAR:
        monkeypatch.setitem(settings, "discvrseq_jar", _REAL_DISCVRSEQ_JAR)
    if _REAL_JAVA17:
        monkeypatch.setitem(settings, "java17_executable", _REAL_JAVA17)
    clear_tool_caches()
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "ACGTTGCA" * 125})
    subprocess.run(["samtools", "dict", "-o", tmp_path / "ref.dict", ref], check=True)
    plain = _write_vcf(
        tmp_path / "sample.vcf",
        [
            "##fileformat=VCFv4.2",
            "##contig=<ID=chr1,length=1000>",
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002",
        ],
        [
            "chr1\t10\t.\tT\tC\t50\tPASS\t.\tGT\t0/1",
            "chr1\t20\t.\tA\tG\t50\tPASS\t.\tGT\t1/1",
            "chr1\t30\t.\tG\tGA\t50\tPASS\t.\tGT\t0/1",
        ],
    )
    vcf = tmp_path / "sample.vcf.gz"
    with vcf.open("wb") as out:
        subprocess.run(["bgzip", "-c", plain], stdout=out, check=True)
    if index == "csi":
        subprocess.run(["tabix", "-C", "-p", "vcf", vcf], check=True)
    elif index == "short-tbi":
        subprocess.run(["tabix", "-p", "vcf", vcf], check=True)
        Path(f"{vcf}.tbi").rename(tmp_path / "sample.vcf.tbi")

    result = api.qc.vcf(
        QcVcfParams(engine="variantqc", vcf_input=vcf, ref=ref, outdir=tmp_path / "qc")
    )

    report = (tmp_path / "qc" / "sample.variantqc.html").read_text(encoding="utf-8")
    assert any(o.role == "variantqc_report" for o in result.outputs)
    assert '{"name":"nSNPs","data":[2,0,2]}' in report
    assert '{"name":"nInsertions","data":[1,0,1]}' in report


_GVCF_HEADER = [
    "##fileformat=VCFv4.2",
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
    '##FORMAT=<ID=PL,Number=G,Type=Integer,Description="Likelihoods">',
    '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">',
    "##contig=<ID=chr1,length=1000>",
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1",
]


def _gvcf(tmp_path: Path, ref_alt: str, extra_header: list[str]) -> Path:
    """Reference blocks, a no-call and two calls, with ``ref_alt`` as the
    symbolic allele (GATK's <NON_REF>, bcftools' <*>)."""
    alt = f",{ref_alt}"
    records = [
        f"chr1\t1\t.\tA\t{ref_alt}\t.\t.\tEND=99\tGT:PL\t0/0:0,30,90",
        f"chr1\t100\t.\tC\tT{alt}\t50\t.\t.\tGT:PL\t0/1:50,0,40,60,70,80",
        f"chr1\t101\t.\tG\t{ref_alt}\t.\t.\tEND=199\tGT:PL\t0/0:0,30,90",
        f"chr1\t200\t.\tT\t{ref_alt}\t.\t.\t.\tGT:PL\t./.:.",
        f"chr1\t300\t.\tA\tG{alt}\t60\t.\t.\tGT:PL\t1/1:90,30,0,90,30,90",
    ]
    header = [_GVCF_HEADER[0], *extra_header, *_GVCF_HEADER[1:]]
    plain = _write_vcf(tmp_path / "s.g.vcf", header, records)
    return _write_bgzf_vcf(plain, tmp_path / "s.g.vcf.gz")


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("ref_alt", "extra_header"),
    [
        (
            "<NON_REF>",
            [
                '##ALT=<ID=NON_REF,Description="Any other allele">',
                "##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)",
            ],
        ),
        ("<*>", ['##ALT=<ID=*,Description="Other alleles">']),
    ],
    ids=["gatk", "bcftools"],
)
def test_vcf_convert_to_vcf_keeps_only_the_variant_calls(
    tmp_path, ref_alt, extra_header
):
    gvcf = _gvcf(tmp_path, ref_alt, extra_header)
    info = api.inspect.inspect(InspectParams(input=gvcf))
    assert info.details is not None and info.details["is_gvcf"] is True
    assert "gVCF: variant calls and reference" in info.text

    result = api.vcf.convert(
        VcfConvertParams(vcf_input=gvcf, to="vcf", outdir=tmp_path / "o")
    )
    out = tmp_path / "o" / "s.vcf.gz"
    assert result.outputs[0].metrics["records"] == 2
    view = _read_vcf_text(out)
    calls = [line.split("\t") for line in view.splitlines() if line[:1] != "#"]
    # The calls keep their genotype, their symbolic allele and its likelihoods go.
    assert [(c[1], c[4], c[9]) for c in calls] == [
        ("100", "T", "0/1:50,0,40"),
        ("300", "G", "1/1:90,30,0"),
    ]
    for gone in ("NON_REF", "GVCFBlock", "ID=*,", "ID=END,"):
        assert gone not in view
    assert Path(f"{out}.tbi").is_file()
    converted = api.inspect.inspect(InspectParams(input=out))
    assert converted.details is not None and converted.details["is_gvcf"] is False
    assert "VCF: variant calls only" in converted.text


@needs_tools("bcftools", "bgzip", "tabix")
def test_vcf_convert_refuses_a_vcf_with_no_reference_blocks(tmp_path):
    gvcf = _gvcf(tmp_path, "<*>", [])
    api.vcf.convert(VcfConvertParams(vcf_input=gvcf, to="vcf", outdir=tmp_path / "o"))
    result = api.vcf.convert(
        VcfConvertParams(vcf_input=tmp_path / "o" / "s.vcf.gz", to="vcf"), check=False
    )
    assert result.error is not None and "is not a gVCF" in result.error.message


@needs_tools("bcftools", "bgzip")
def test_vcf_index_then_unindex(tmp_path):
    gvcf = _gvcf(tmp_path, "<*>", [])
    indexed = api.vcf.index(VcfIndexParams(vcf_input=gvcf))
    assert [o.role for o in indexed.outputs] == ["vcf_index"]
    assert Path(f"{gvcf}.tbi").is_file()
    info = api.inspect.inspect(InspectParams(input=gvcf))
    assert info.details is not None and info.details["indexed"] is True

    removed = api.vcf.unindex(VcfUnindexParams(vcf_input=gvcf))
    assert removed.metrics["removed_indexes"] == 1
    assert not list(tmp_path.glob("*.tbi")) and not list(tmp_path.glob("*.csi"))


@needs_tools("bcftools")
def test_vcf_index_refuses_text_it_cannot_index(tmp_path):
    plain = _gvcf(tmp_path, "<*>", []).with_suffix("")  # s.g.vcf
    result = api.vcf.index(VcfIndexParams(vcf_input=plain), check=False)
    assert result.error is not None and "vcf compress" in result.error.message
    assert not Path(f"{plain}.tbi").exists()


@needs_tools("bcftools", "bgzip")
@pytest.mark.parametrize("vendor", ["gzip", "plain"])
def test_vcf_bgzf_recompresses_a_vendor_vcf_without_changing_it(tmp_path, vendor):
    from wgsextract_cli.core.bgzf import is_bgzf

    plain = _gvcf(tmp_path, "<*>", []).with_suffix("")  # s.g.vcf
    source = plain
    if vendor == "gzip":  # what lab vendors often deliver
        source = tmp_path / "vendor.vcf.gz"
        source.write_bytes(gzip.compress(plain.read_bytes()))
    result = api.vcf.compress(
        VcfCompressParams(vcf_input=source, outdir=tmp_path / "o")
    )
    out = tmp_path / "o" / (source.name if vendor == "gzip" else "s.g.vcf.gz")
    assert [o.role for o in result.outputs] == ["bgzf_vcf", "bgzf_vcf_index"]
    assert is_bgzf(str(out)) and Path(f"{out}.tbi").is_file()
    assert gzip.decompress(out.read_bytes()) == plain.read_bytes()

    again = api.vcf.compress(VcfCompressParams(vcf_input=out), check=False)
    assert again.error is not None and "BGZF already" in again.error.message


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX read permissions")
def test_1993_private_staging_does_not_make_an_index_of_a_public_vcf_private(tmp_path):
    compressed = _gvcf(tmp_path, "<*>", [])
    source = compressed.with_suffix("")
    source.chmod(0o600)
    target = tmp_path / "public.vcf.gz"
    target.write_bytes(compressed.read_bytes())
    target.chmod(0o644)
    old_umask = os.umask(0o022)
    try:
        code, _stdout, stderr = run_cli_in_process(
            [
                "vcf",
                "compress",
                "--input",
                str(source),
                "--output",
                str(target),
            ]
        )
    finally:
        os.umask(old_umask)
    assert code == 0, stderr
    assert target.stat().st_mode & 0o777 == 0o644
    assert Path(f"{target}.tbi").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("occupied", [False, True])
def test_2109_copy_pair_publication_on_a_filesystem_without_hard_links(
    tmp_path, monkeypatch, occupied
):
    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, "Hard links are not supported")

    work = tmp_path / "work"
    work.mkdir()
    source = work / "staged.vcf.gz"
    index = work / "staged.vcf.gz.tbi"
    source.write_bytes(b"finished copy")
    index.write_bytes(b"finished index")
    copy = tmp_path / "calls.vcf.gz"
    sidecar = tmp_path / "calls.vcf.gz.tbi"
    monkeypatch.setattr(os, "link", no_links)
    if occupied:
        copy.write_bytes(b"previous copy")
        with pytest.raises(FileExistsError):
            publish_new_output_set({index: sidecar, source: copy})
        assert copy.read_bytes() == b"previous copy"
        assert not sidecar.exists()
    else:
        with output_publication_scope():
            publish_new_output_set({index: sidecar, source: copy})
            assert copy.read_bytes() == b"finished copy"
            assert sidecar.read_bytes() == b"finished index"
            with pytest.raises(WGSExtractError, match="waiting for lock"):
                with publication_lock(copy, timeout=0):
                    pytest.fail(
                        "Another publisher could replace the copy before the manifest."
                    )
        with publication_lock(copy, timeout=0):
            assert copy.read_bytes() == b"finished copy"


@needs_tools("bcftools", "bgzip", "tabix")
def test_2109_library_leaves_oversized_padded_bgzf_siblings_unpaired(tmp_path):
    person = tmp_path / "Sample"
    person.mkdir()
    copy = _gvcf(person, "<*>", [])
    with copy.open("ab") as stream:
        stream.write(BGZF_EOF * 750_000)
    with _serve(tmp_path, [person]) as client:
        _, library = client.request("GET", "/library?include_unlisted=1")
        files = {file["name"]: file for p in library["people"] for file in p["files"]}
        source = files[copy.with_suffix("").name]
        assert "compressed_copy_id" not in source
        assert "already exists" in source["readiness"]["index_blocker"]


def test_vcf_index_and_unindex_reserve_the_vcfs_folder(tmp_path):
    # PR #1740 review: the index changes beside the VCF, whatever outdir says.
    vcf = tmp_path / "in" / "s.vcf.gz"
    for cls in (VcfIndexParams, VcfUnindexParams):
        folders = list(cls(vcf_input=vcf, outdir=tmp_path / "out").write_folders())
        assert folders == [vcf.parent]


@needs_tools("bcftools", "bgzip")
def test_vcf_index_refuses_a_short_index_name_another_vcf_shares(tmp_path):
    # PR #1740 review: s.vcf.gz and s.vcf.bgz both read s.vcf.csi.
    gvcf = _gvcf(tmp_path, "<*>", [])
    vcf = tmp_path / "s.vcf.gz"
    gvcf.rename(vcf)
    (tmp_path / "s.vcf.bgz").write_bytes(vcf.read_bytes())
    shared = tmp_path / "s.vcf.csi"
    shared.write_bytes(b"sibling's index")
    for run in (api.vcf.index, api.vcf.unindex):
        params = (VcfIndexParams if run is api.vcf.index else VcfUnindexParams)(
            vcf_input=vcf
        )
        result = run(params, check=False)
        assert (
            result.error is not None and "share the index name" in result.error.message
        )
    assert shared.read_bytes() == b"sibling's index"


@needs_tools("bcftools", "bgzip", "tabix")
def test_vcf_bgzf_unindexed_output_drops_the_old_index(tmp_path, caplog):
    # PR #1740 review: an index from an earlier output would describe other offsets.
    lines = _GVCF_HEADER + [
        "chr1\t300\t.\tA\tG\t60\t.\t.\tGT:PL\t1/1:90,30,0",
        "chr1\t100\t.\tC\tT\t50\t.\t.\tGT:PL\t0/1:50,0,40",  # unsorted
    ]
    source = tmp_path / "vendor.vcf.gz"
    source.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
    out = tmp_path / "o" / "vendor.vcf.gz"
    out.parent.mkdir()
    out.write_bytes(b"earlier output")
    Path(f"{out}.tbi").write_bytes(b"earlier index")
    result = api.vcf.compress(VcfCompressParams(vcf_input=source, outdir=out.parent))
    assert [w.code for w in result.warnings] == ["vcf_bgzf_unindexed"]
    assert "isn't sorted by position" in result.warnings[0].message
    assert ".wgse" not in caplog.text
    assert not Path(f"{out}.tbi").exists()
    assert gzip.decompress(out.read_bytes()) == gzip.decompress(source.read_bytes())


@needs_tools("bcftools", "bgzip", "tabix")
def test_vcf_convert_keeps_the_span_of_symbolic_calls(tmp_path):
    # PR #1740 review: END is a <DEL>'s span, not only a block's.
    header = [
        _GVCF_HEADER[0],
        '##ALT=<ID=DEL,Description="Deletion">',
        *_GVCF_HEADER[1:],
    ]
    records = [
        "chr1\t1\t.\tA\t<*>\t.\t.\tEND=99\tGT:PL\t0/0:0,30,90",
        "chr1\t100\t.\tC\t<DEL>,<*>\t50\t.\tEND=200\tGT:PL\t0/1:50,0,40,60,70,80",
    ]
    plain = _write_vcf(tmp_path / "sv.g.vcf", header, records)
    gvcf = _write_bgzf_vcf(plain, tmp_path / "sv.g.vcf.gz")
    api.vcf.convert(VcfConvertParams(vcf_input=gvcf, to="vcf", outdir=tmp_path / "o"))
    view = _read_vcf_text(tmp_path / "o" / "sv.vcf.gz")
    calls = [line.split("\t") for line in view.splitlines() if line[:1] != "#"]
    assert [(c[1], c[4], c[7]) for c in calls] == [
        ("100", "<DEL>", "END=200;AC=1;AN=2")
    ]
    assert "##INFO=<ID=END," in view


def test_unindexed_counts_ignores_blank_lines(tmp_path):
    from wgsextract_cli.commands.inspect.vcf import _unindexed_counts

    path = tmp_path / "blank.vcf"
    path.write_text("##fileformat=VCFv4.2\n\n \t\nchr1\t1\t.\tA\tC\t.\t.\t.\n")
    assert _unindexed_counts(path) == (1, {"chr1": 1}, ["chr1"])


def test_unindexed_counts_truncated_gzip(tmp_path):
    from wgsextract_cli.commands.inspect.vcf import _unindexed_counts

    path = tmp_path / "truncated.vcf.gz"
    path.write_bytes(gzip.compress(b"##fileformat=VCFv4.2\n", mtime=0)[:-8])
    assert _unindexed_counts(path) == (None, {}, [])
