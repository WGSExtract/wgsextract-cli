"""Exact per-run CLI approval and the fallback when reference admission is incomplete."""

import gzip
import json
import os
import struct
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import install_cached_build_parser
from tests.consent_disclosure import record_consent_access
from tests.fake_tool_launchers import HOST_IS_WINDOWS_ARM64, python_tool
from tests.htslib_helpers import needs_tools, write_build_vcf
from tests.online_only_helpers import _forbid_reads, _offline
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api import (
    AncestryRelateParams,
    DataCheckParams,
    InspectParams,
    ReadsConvertParams,
    RefCheckParams,
    RefIndexParams,
    RefListParams,
    WorkflowRunParams,
)
from wgsextract_cli.api._params import Params
from wgsextract_cli.cli import online_only as cli_online_only
from wgsextract_cli.commands.ancestry._cfasta_relate import resolve_relate_reference
from wgsextract_cli.commands.ref.core_commands import run_check
from wgsextract_cli.commands.ref.dense_sa import list_dense_sa
from wgsextract_cli.core import dense_suffix_array, execution_context, online_only
from wgsextract_cli.core.alignment.bwa_index import INDEX_SUFFIXES
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.raw.reader import ConsensusFastaReader
from wgsextract_cli.core.ref_library.annotation_resolver import (
    require_annotation_fingerprint_access,
)
from wgsextract_cli.core.ref_library.assets import (
    MAX_INDEX_BYTES,
    read_fai_lengths,
    sequence_dictionary,
)
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.run_log import tool_hook
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.main import main
from wgsextract_cli.server import job_paths, online_only_inputs
from wgsextract_cli.server.online_only_approval import approval_keys

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _cache_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)


def _bgzf_bytes(data: bytes) -> bytes:
    from tests.vep_pgs_helpers import BGZF_EOF, bgzf_block

    return bgzf_block(data) + BGZF_EOF


def _write_header_bam(path: Path, contigs: Sequence[tuple[str, int]]) -> Path:
    try:
        import pysam
    except ImportError:
        sam_path = path.with_suffix(".sam")
        sam_lines = [
            "@HD\tVN:1.6\tSO:coordinate",
            *(f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs),
        ]
        sam_path.write_bytes(("\n".join(sam_lines) + "\n").encode())
        run_command(["samtools", "view", "-b", "-o", str(path), str(sam_path)])
        return path

    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": name, "LN": length} for name, length in contigs],
    }
    with pysam.AlignmentFile(str(path), "wb", header=header):
        pass
    return path


def _write_native_fake(
    bindir: Path, name: str, posix_script: bytes, windows_script: bytes
) -> Path:
    if os.name == "nt":
        if HOST_IS_WINDOWS_ARM64:
            # python_tool removes {name}.cmd when it creates {name}.exe.
            payload = bindir / f"{name}-payload.cmd"
            payload.write_bytes(windows_script)
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(payload)]
            return python_tool(
                bindir,
                name,
                f"import subprocess, sys\nraise SystemExit(subprocess.call({command!r} + sys.argv[1:]))\n",
            )
        launcher = bindir / f"{name}.cmd"
        launcher.write_bytes(windows_script)
        return launcher
    launcher = bindir / name
    launcher.write_bytes(posix_script)
    launcher.chmod(0o755)
    return launcher


def test_check_reference_inputs_skips_admission_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_admission(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Linux does not need cloud-placeholder admission")

    monkeypatch.setattr(cli_online_only, "cloud_placeholders_supported", lambda: False)
    monkeypatch.setattr(
        online_only_inputs, "online_only_input_entries", unexpected_admission
    )
    cli_online_only.check_reference_inputs(RefCheckParams(ref=tmp_path))


def test_ftdna_vcf_repair_ignores_online_only_configured_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ref = tmp_path / "unused.fa"
    ref.touch()
    _offline(monkeypatch, ref)
    config = tmp_path / "config.toml"
    config.write_text(f"reference_fasta = {json.dumps(str(ref))}\n", encoding="utf-8")
    vcf = Path(__file__).parent / "fixtures" / "ftdna_vcf" / "legacy_filters.vcf"

    main(
        [
            "--config",
            str(config),
            "--json",
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(vcf),
            "--outdir",
            str(tmp_path),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert result["outputs"][0]["role"] == "repaired_vcf"


@needs_tools("bcftools")
@pytest.mark.parametrize("engine", ["bcftools", "granite"])
def test_qc_vcf_ignores_online_only_configured_fasta_for_reference_free_engines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    engine: str,
) -> None:
    ref = tmp_path / "unused.fa"
    ref.touch()
    _offline(monkeypatch, ref)
    config = tmp_path / "config.toml"
    granite_config = ""
    if engine == "granite":
        granite = _write_native_fake(
            tmp_path,
            "granite",
            b"#!/bin/sh\n"
            b'if [ "$1" != "qcVCF" ]; then exit 2; fi\n'
            b"shift\n"
            b'in=""\n'
            b'out=""\n'
            b'ped=""\n'
            b'has_sample=""\n'
            b'while [ "$#" -gt 0 ]; do\n'
            b'  case "$1" in\n'
            b"    -i)\n"
            b'      if [ "$#" -lt 2 ] || [ -z "$2" ]; then exit 2; fi\n'
            b'      case "$2" in -*) exit 2 ;; esac\n'
            b'      in="$2"\n'
            b"      shift 2\n"
            b"      ;;\n"
            b"    -o)\n"
            b'      if [ "$#" -lt 2 ] || [ -z "$2" ]; then exit 2; fi\n'
            b'      case "$2" in -*) exit 2 ;; esac\n'
            b'      out="$2"\n'
            b"      shift 2\n"
            b"      ;;\n"
            b"    -p)\n"
            b'      if [ "$#" -lt 2 ] || [ -z "$2" ]; then exit 2; fi\n'
            b'      case "$2" in -*) exit 2 ;; esac\n'
            b'      ped="$2"\n'
            b"      shift 2\n"
            b"      ;;\n"
            b"    --samples)\n"
            b"      shift\n"
            b'      if [ "$#" -eq 0 ] || [ -z "$1" ]; then exit 2; fi\n'
            b'      case "$1" in -*) exit 2 ;; esac\n'
            b'      while [ "$#" -gt 0 ]; do\n'
            b'        case "$1" in\n'
            b"          -i|-o|-p|--ti_tv|--het_hom|--trio_errors) break ;;\n"
            b"          -*) exit 2 ;;\n"
            b"          *)\n"
            b"            has_sample=1\n"
            b"            shift\n"
            b"            ;;\n"
            b"        esac\n"
            b"      done\n"
            b"      ;;\n"
            b"    --ti_tv|--het_hom|--trio_errors)\n"
            b"      shift\n"
            b"      ;;\n"
            b"    *)\n"
            b"      exit 2\n"
            b"      ;;\n"
            b"  esac\n"
            b"done\n"
            b'if [ -z "$in" ] || [ -z "$out" ] || [ -z "$ped" ] || [ -z "$has_sample" ]; then exit 2; fi\n'
            b"printf '{}' > \"$out\"\n",
            b"@echo off\n"
            b'if not "%~1"=="qcVCF" exit /b 2\n'
            b"shift\n"
            b'set "IN="\n'
            b'set "OUT="\n'
            b'set "PED="\n'
            b'set "HAS_SAMPLE="\n'
            b":loop\n"
            b'if "%~1"=="" goto done\n'
            b'if "%~1"=="-i" goto opt_i\n'
            b'if "%~1"=="-o" goto opt_o\n'
            b'if "%~1"=="-p" goto opt_p\n'
            b'if "%~1"=="--samples" goto opt_samples\n'
            b'if "%~1"=="--ti_tv" goto opt_flag\n'
            b'if "%~1"=="--het_hom" goto opt_flag\n'
            b'if "%~1"=="--trio_errors" goto opt_flag\n'
            b"exit /b 2\n"
            b":opt_i\n"
            b'if "%~2"=="" exit /b 2\n'
            b'set "VAL=%~2"\n'
            b'if "%VAL:~0,1%"=="-" exit /b 2\n'
            b'set "IN=%~2"\n'
            b"shift\n"
            b"shift\n"
            b"goto loop\n"
            b":opt_o\n"
            b'if "%~2"=="" exit /b 2\n'
            b'set "VAL=%~2"\n'
            b'if "%VAL:~0,1%"=="-" exit /b 2\n'
            b'set "OUT=%~2"\n'
            b"shift\n"
            b"shift\n"
            b"goto loop\n"
            b":opt_p\n"
            b'if "%~2"=="" exit /b 2\n'
            b'set "VAL=%~2"\n'
            b'if "%VAL:~0,1%"=="-" exit /b 2\n'
            b'set "PED=%~2"\n'
            b"shift\n"
            b"shift\n"
            b"goto loop\n"
            b":opt_samples\n"
            b"shift\n"
            b'if "%~1"=="" exit /b 2\n'
            b'set "VAL=%~1"\n'
            b'if "%VAL:~0,1%"=="-" exit /b 2\n'
            b":sample_loop\n"
            b'if "%~1"=="" goto done\n'
            b'if "%~1"=="-i" goto loop\n'
            b'if "%~1"=="-o" goto loop\n'
            b'if "%~1"=="-p" goto loop\n'
            b'if "%~1"=="--ti_tv" goto loop\n'
            b'if "%~1"=="--het_hom" goto loop\n'
            b'if "%~1"=="--trio_errors" goto loop\n'
            b'set "VAL=%~1"\n'
            b'if "%VAL:~0,1%"=="-" exit /b 2\n'
            b'set "HAS_SAMPLE=1"\n'
            b"shift\n"
            b"goto sample_loop\n"
            b":opt_flag\n"
            b"shift\n"
            b"goto loop\n"
            b":done\n"
            b'if "%IN%"=="" exit /b 2\n'
            b'if "%OUT%"=="" exit /b 2\n'
            b'if "%PED%"=="" exit /b 2\n'
            b'if "%HAS_SAMPLE%"=="" exit /b 2\n'
            b'echo {}> "%OUT%"\n',
        )
        granite_config = f"granite_executable = {json.dumps(str(granite))}\n"
    config.write_text(
        f"reference_fasta = {json.dumps(str(ref))}\n" + granite_config,
        encoding="utf-8",
    )
    vcf = write_build_vcf(tmp_path / "sample.vcf")
    options = ["--engine", engine, "--samples", "HG002"] if engine == "granite" else []

    main(
        [
            "--config",
            str(config),
            "--json",
            "qc",
            "vcf",
            "--input",
            str(vcf),
            "--outdir",
            str(tmp_path),
            *options,
        ]
    )

    assert json.loads(capsys.readouterr().out)["status"] == "ok"


def test_child_args_forwards_only_exact_file_approvals(tmp_path: Path) -> None:
    keys = frozenset(
        execution_context.online_only_key(tmp_path / name)
        for name in ("a library.fa.fai", "b.fa")
    )
    with execution_context.bound(
        approved_online_only=keys | approval_keys((), (tmp_path,)),
    ):
        assert sorted(online_only.child_args()) == [
            f"--allow-online-only={key}" for key in sorted(keys)
        ]


def test_allow_online_only_rejects_parent_components(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    approval = tmp_path / "link" / ".." / "ref.fa"
    with pytest.raises(SystemExit) as denied:
        main(["help", "references", "--allow-online-only", str(approval)])
    assert denied.value.code == 2
    error = capsys.readouterr().err
    assert "--allow-online-only" in error
    assert "must not contain '..' components" in error


def test_reference_approval_cannot_cross_a_symlink_with_parent_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refs = tmp_path / "refs"
    refs.mkdir()
    subdir = tmp_path / "cloud" / "subdir"
    subdir.mkdir(parents=True)
    link = refs / "link"
    try:
        link.symlink_to(subdir, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Directory symlinks are unavailable: {error}")
    approved, cloud = refs / "ref.fa", subdir.parent / "ref.fa"
    approved_index, cloud_index = Path(f"{approved}.fai"), Path(f"{cloud}.fai")
    for fasta in (approved, cloud):
        fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    for index in (approved_index, cloud_index):
        index.write_text("chr1\t4\t6\t4\t5\n", encoding="utf-8")
    _offline(monkeypatch, approved, cloud, approved_index, cloud_index)
    alias = link / ".." / "ref.fa"
    key = execution_context.online_only_key
    assert key(alias) != key(approved)

    with execution_context.bound(
        cli_run=True,
        approved_online_only=frozenset(map(key, (approved, approved_index))),
    ):
        with pytest.raises(UsageError, match="must not contain"):
            cli_online_only.check_reference_inputs(RefCheckParams(ref=alias))
        with (
            pytest.raises(UsageError, match="must not contain"),
            online_only.reference_read(alias),
        ):
            pytest.fail(
                "Approval of refs/ref.fa must not authorize reading through link/.."
            )
        assert read_fai_lengths(approved) == {"chr1": 4}
        assert read_fai_lengths(alias) == {}


@needs_tools("samtools")
def test_ref_verify_accepts_local_parent_path_on_cloud_platforms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    _offline(monkeypatch)  # Simulate placeholder support with no online-only files.

    main(["ref", "check", "--ref", "../ref.fa", "--network", "off", "--json"])

    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert result["metrics"]["contigs"] == 1


def test_ref_verify_refuses_parent_path_when_cloud_status_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    alias = work / ".." / fasta.name
    _offline(monkeypatch)
    stat = os.stat

    def unconfirmed(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if path in (alias, str(alias)):
            raise PermissionError("Reference metadata is unavailable")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", unconfirmed)
    with execution_context.bound(cli_run=True):
        with pytest.raises(UsageError, match="must not contain"):
            cli_online_only.check_reference_inputs(RefCheckParams(ref=alias))
        with (
            pytest.raises(UsageError, match="must not contain"),
            online_only.reference_read(alias),
        ):
            pytest.fail("Cannot read a parent path whose cloud status is unconfirmed")


@pytest.mark.parametrize("source_online_only", [False, True], ids=["local", "cloud"])
def test_cli_discloses_both_cfasta_indexes_without_approving_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_online_only: bool
) -> None:
    source = tmp_path / "consensus.fa.gz"
    source.write_bytes(_bgzf_bytes(b">chr1 [format=wgse-consensus-fasta/1.0]\nACGT\n"))
    indexes = {Path(f"{source}.fai"), Path(f"{source}.gzi")}
    for index in indexes:
        index.touch()
    placeholders = indexes | {source} if source_online_only else indexes
    _offline(monkeypatch, *placeholders)
    attempts = _forbid_reads(monkeypatch, placeholders)

    with (
        execution_context.bound(cli_run=True),
        pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied,
    ):
        cli_online_only.check_reference_inputs(InspectParams(input=source))

    assert set(str(denied.value).splitlines()[1:]) == {f"  {path}" for path in indexes}
    assert attempts == []


def test_raw_info_cli_can_read_the_explicit_online_only_cfasta_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = tmp_path / "sample.cfa"
    sample.write_bytes(b">chr1\nACGT\n")
    Path(f"{sample}.fai").write_bytes(b"chr1\t4\t6\t4\t5\n")
    _offline(monkeypatch, sample)

    main(
        [
            "inspect",
            "--input",
            str(sample),
            "--detailed",
            "--network",
            "off",
            "--json",
        ]
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    with execution_context.bound(cli_run=True):
        with ConsensusFastaReader(sample) as reader:
            assert reader.fetch_region("chr1", 1, 4).sequence == "ACGT"
        with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
            ConsensusFastaReader(sample, reference=True)


@needs_tools("samtools")
@pytest.mark.parametrize("approved", [False, True], ids=["refused", "approved"])
def test_relate_cli_guards_gzip_cfasta_reference_after_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approved: bool
) -> None:
    source = tmp_path / "sample.cfa"
    source.write_bytes(b">chr1 [format=wgse-consensus-fasta/1.0]\nACGT\n")
    fasta = tmp_path / "ref.fa.gz"
    contents = b">chr1\nACGT\n"
    fasta.write_bytes(gzip.compress(contents))
    sibling = tmp_path / "ref.fa"
    sibling.write_bytes(b">chr1\nAAAA\n")
    Path(f"{sibling}.fai").write_bytes(b"chr1\t4\t6\t4\t5\n")
    params = AncestryRelateParams(inputs=(source,), ref=fasta)
    verify_fasta = ReferenceLibrary.verify_fasta

    def verify_then_evict(library: ReferenceLibrary) -> None:
        verify_fasta(library)
        _offline(monkeypatch, sibling, fasta)

    _offline(monkeypatch, sibling)
    with (
        execution_context.bound(
            cli_run=True,
            approved_online_only=approval_keys((fasta,) if approved else ()),
        ),
        record_consent_access() as access,
        ExitStack() as stack,
    ):
        cli_online_only.check_reference_inputs(params)
        monkeypatch.setattr(ReferenceLibrary, "verify_fasta", verify_then_evict)
        if approved:
            prepared = resolve_relate_reference(
                str(source), "cfasta", fasta, str(tmp_path), stack, {}
            )
            assert Path(prepared).read_bytes() == contents
            assert Path(f"{prepared}.fai").is_file()
            assert access.opened_paths == {fasta.resolve()}
        else:
            with pytest.raises(
                OnlineOnlyError, match="--allow-online-only PATH"
            ) as denied:
                resolve_relate_reference(
                    str(source), "cfasta", fasta, str(tmp_path), stack, {}
                )
            assert f"\n  {fasta}" in str(denied.value)
            access.assert_disclosed()


@pytest.mark.parametrize("locus", ["1", "1-2"], ids=["site", "region"])
@pytest.mark.parametrize("approved", [False, True], ids=["refused", "approved"])
def test_lookup_cli_guards_cfasta_reference_after_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    locus: str,
    approved: bool,
) -> None:
    source = tmp_path / "sample.cfa"
    source.write_bytes(b">chr1 [format=wgse-consensus-fasta/1.0]\nTCGT\n")
    fasta = tmp_path / "ref.fa"
    fasta.write_bytes(b">chr1\nACGT\n")
    Path(f"{fasta}.fai").write_bytes(b"chr1\t4\t6\t4\t5\n")
    args = [
        "lookup",
        "variant",
        "--input",
        str(source),
        "--ref",
        str(fasta),
        "--locus",
        f"GRCh38:chr1:{locus}",
        "--build",
        "GRCh38",
        "--network",
        "off",
        "--json",
    ]
    check_reference_inputs = cli_online_only.check_reference_inputs

    def admit_then_evict(params: Params) -> None:
        check_reference_inputs(params)
        _offline(monkeypatch, fasta)

    _offline(monkeypatch)
    monkeypatch.setattr(cli_online_only, "check_reference_inputs", admit_then_evict)
    with record_consent_access() as access:
        if not approved:
            with pytest.raises(SystemExit) as denied:
                main(args)
            assert denied.value.code == 2
            error = capsys.readouterr().err
            assert f"\n  {fasta}" in error
            assert "--allow-online-only PATH" in error
            access.assert_disclosed()
        else:
            main([*args, "--allow-online-only", str(fasta)])
            result = json.loads(capsys.readouterr().out)
            assert result["status"] == "ok"
            target = "site" if locus == "1" else "region"
            [call] = result["details"][target]["calls"]
            assert call["ref"] == "A"
            assert call["alts"] == ["T"]
            assert access.opened_paths == {fasta.resolve()}


def test_analyze_cli_discloses_inferred_cadd_indel_track_index_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    sample = write_build_vcf(tmp_path / "sample.vcf")
    table = library / "cadd_indel_hg38.tsv.gz"
    index = Path(f"{table}.tbi")
    placeholders = {table, index, manifest_path(index)}
    for path in placeholders:
        path.touch()
    _offline(monkeypatch, *placeholders)
    attempts = _forbid_reads(monkeypatch, placeholders)
    params = WorkflowRunParams(ref=library, vcf_inputs=(sample,))

    with (
        execution_context.bound(cli_run=True),
        pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied,
    ):
        cli_online_only.check_reference_inputs(params)

    assert set(str(denied.value).splitlines()[1:]) == {
        f"  {path}" for path in placeholders
    }
    with execution_context.bound(
        cli_run=True, approved_online_only=approval_keys(placeholders)
    ):
        cli_online_only.check_reference_inputs(params)
    assert attempts == []


def test_cli_annotation_fingerprint_refuses_an_index_not_named_at_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = tmp_path / "gnomad_hg38.vcf.gz"
    index = table.with_suffix(".csi")
    for path in (table, index):
        path.touch()
    _offline(monkeypatch, index)

    with (
        execution_context.bound(cli_run=True),
        pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied,
    ):
        require_annotation_fingerprint_access(str(table))

    assert str(denied.value).splitlines()[1:] == [f"  {index}"]


def _forbid_tool_read(fasta: Path) -> Callable[[Sequence[str]], None]:
    def check(argv: Sequence[str]) -> None:
        if str(fasta) in argv[1:]:
            pytest.fail(f"Unexpected subprocess read of online-only FASTA: {argv}")

    return check


@needs_tools("samtools")
def test_reference_library_guards_explicit_fasta_before_header_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    with monkeypatch.context() as admission:
        _offline(admission)  # Simulate cloud-aware admission while the FASTA is local.
        cli_online_only.check_reference_inputs(RefCheckParams(ref=fasta))
    _offline(monkeypatch, fasta)

    with (
        execution_context.bound(cli_run=True),
        tool_hook(_forbid_tool_read(fasta)),
        pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"),
    ):
        ReferenceLibrary(fasta)


@pytest.mark.parametrize("read_fasta", [sequence_dictionary, build_fasta_indexes])
@needs_tools("samtools")
def test_samtools_reference_helpers_refuse_unapproved_fasta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read_fasta: Callable[[Path], object],
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    _offline(monkeypatch, fasta)
    attempts = _forbid_reads(monkeypatch, {fasta})

    with (
        execution_context.bound(cli_run=True),
        tool_hook(_forbid_tool_read(fasta)),
        pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"),
    ):
        read_fasta(fasta)
    assert not attempts


@needs_tools("samtools")
def test_verify_reference_fasta_refuses_sidecars_after_admission_hits_probe_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    bam = _write_header_bam(tmp_path / "sample.bam", [("chr1", 4)])
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    fasta = hidden / "ref.fa.gz"
    fasta.write_bytes(_bgzf_bytes(b">chr1\nACGT\n"))
    sidecars = {hidden / "ref.dict", hidden / "ref.fa.gz.fai", hidden / "ref.fa.gz.gzi"}
    for sidecar in sidecars:
        sidecar.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"files": {"ref": "hidden/ref.fa.gz"}}).ljust(MAX_INDEX_BYTES + 1),
        encoding="utf-8",
    )
    params = ReadsConvertParams(to="cram", input=bam, ref=library)
    _offline(monkeypatch, *sidecars)

    with monkeypatch.context() as patch, execution_context.bound(cli_run=True):
        attempts = _forbid_reads(patch, sidecars | {manifest})
        with online_only.local_reads_only():
            admission = job_paths.online_only_input_entries(
                "reads/convert", params, params.to_dict(), None, references_only=True
            )
        assert admission.unconfirmed_references == (manifest,)
        assert admission.entries == ()
        cli_online_only.check_reference_inputs(params)
        assert not attempts

    with monkeypatch.context() as patch, execution_context.bound(cli_run=True):
        attempts = _forbid_reads(patch, sidecars)
        with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied:
            ReferenceLibrary(library, input_path=bam)
        assert {f"  {path}" for path in sidecars} <= set(str(denied.value).splitlines())
        assert not attempts

    with execution_context.bound(
        cli_run=True,
        approved_online_only=frozenset(
            map(execution_context.online_only_key, sidecars)
        ),
    ):
        assert ReferenceLibrary(library, input_path=bam).fasta == str(fasta)


@needs_tools("samtools", "bgzip")
def test_ref_verify_discovers_and_guards_sidecars_for_a_library_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    fasta = genomes / "ref.fa.gz"
    fasta.write_bytes(_bgzf_bytes(b">chr1\nACGT\n"))
    dictionary = genomes / "ref.dict"
    (genomes / "ref.fa.gz.fai").write_bytes(b"chr1\t4\t6\t4\t5\n")
    (genomes / "ref.fa.gz.gzi").write_bytes(struct.pack("<Q", 0))
    dictionary.write_bytes(
        (
            "@HD\tVN:1.0\tSO:unsorted\n"
            f"@SQ\tSN:chr1\tLN:4\tM5:f1f8f4bf413b16ad135722aa4591043e\tUR:{fasta.as_uri()}\n"
        ).encode()
    )
    sidecars = {dictionary, genomes / "ref.fa.gz.fai", genomes / "ref.fa.gz.gzi"}
    _offline(monkeypatch, *sidecars)
    params = RefCheckParams(ref=tmp_path)

    with monkeypatch.context() as patch:
        attempts = _forbid_reads(patch, sidecars)
        with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as early:
            cli_online_only.check_reference_inputs(params)
        # Check the guard independently: discovery may be incomplete, or a
        # file may become online-only after admission.
        with (
            execution_context.bound(cli_run=True),
            pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as late,
        ):
            run_check(params)
        for refusal in (early, late):
            assert {f"  {path}" for path in sidecars} <= set(
                str(refusal.value).splitlines()
            )
        assert not attempts

    main(
        [
            "ref",
            "check",
            "--ref",
            str(tmp_path),
            "--network",
            "off",
            "--json",
            *(f"--allow-online-only={path}" for path in sorted(sidecars)),
        ]
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


@needs_tools("samtools", "bgzip", "bwa")
def test_ref_index_does_not_need_approval_for_indexes_it_replaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fasta = tmp_path / "ref.fa.gz"
    fasta.write_bytes(_bgzf_bytes(b">chr1\nACGT\n"))
    fai, gzi, dictionary = (
        tmp_path / n for n in ("ref.fa.gz.fai", "ref.fa.gz.gzi", "ref.dict")
    )
    for output in (fai, gzi, dictionary):
        output.write_text("old index", encoding="utf-8")
    _offline(monkeypatch, fai, gzi, dictionary)

    main(["ref", "index", "--ref", str(fasta), "--network", "off", "--json"])

    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert fai.read_text(encoding="utf-8").startswith("chr1\t4\t")
    assert b"SN:chr1\tLN:4" in dictionary.read_bytes()
    assert gzi.read_bytes() != b"old index"


def test_ref_index_still_requires_approval_for_the_checksum_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    receipt = manifest_path(fasta)
    receipt.touch()
    _offline(monkeypatch, receipt)
    attempts = _forbid_reads(monkeypatch, {receipt})

    with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as denied:
        cli_online_only.check_reference_inputs(RefIndexParams(ref=fasta))

    assert f"  {receipt}" in str(denied.value).splitlines()
    assert not attempts


def test_ref_status_inventory_only_lists_online_only_fasta_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    fasta = genomes / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    _offline(monkeypatch, fasta)
    attempts = _forbid_reads(monkeypatch, {fasta})

    with tool_hook(_forbid_tool_read(fasta)):
        main(["ref", "status", "--inventory-only", "--ref", str(fasta), "--json"])

    inventory = json.loads(capsys.readouterr().out)["details"]
    assert [entry["path"] for entry in inventory["genomes"]] == [str(fasta)]
    assert not attempts


def test_ref_status_inventory_only_with_verify_resource_keeps_reference_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    _offline(monkeypatch, fasta)

    with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
        cli_online_only.check_reference_inputs(
            DataCheckParams(dataset="gene-map", ref=fasta)
        )


def test_ref_dense_sa_delete_does_not_need_fasta_download_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    index = dense_suffix_array.side_file(str(fasta), 16)
    index.touch()
    _offline(monkeypatch, fasta, index)
    attempts = _forbid_reads(monkeypatch, {fasta, index})

    main(
        [
            "ref",
            "remove",
            "--dense-sa",
            "--ref",
            str(fasta),
            "--network",
            "off",
        ]
    )

    assert fasta.is_file()
    assert not index.exists()
    assert not attempts


def test_ref_gene_map_delete_uses_online_only_fasta_only_as_library_locator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    fasta = genomes / "ref.fa"
    fasta.touch()
    fai = Path(f"{fasta}.fai")
    fai.touch()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    gene_map = downloads / "genes_hg38.tsv"
    gene_map.touch()
    _offline(monkeypatch, fasta, fai)
    attempts = _forbid_reads(monkeypatch, {fasta, fai})

    main(["data", "remove", "gene-map", "--ref", str(fasta), "--network", "off"])

    assert not gene_map.exists()
    assert fasta.is_file()
    assert not attempts


def test_ref_dense_sa_list_estimates_without_fasta_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.touch()
    Path(f"{fasta}.sa").write_bytes(struct.pack("<7Q", 0, 0, 0, 0, 0, 32, 800_000))
    bwt = Path(f"{fasta}.bwt")
    bwt.touch()
    _offline(monkeypatch, fasta, bwt)
    attempts = _forbid_reads(monkeypatch, {fasta, bwt})

    main(
        [
            "ref",
            "list",
            "--dense-sa",
            "--ref",
            str(fasta),
            "--network",
            "off",
        ]
    )

    assert "builds one (0.1 MB)" in capsys.readouterr().out
    assert not attempts


@pytest.fixture
def dense_sa_wgse_bwa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / "bin"
    binary.mkdir()
    caps = (
        '{"schema_version": 1, "engine": "bwa", "engine_version": "0.7.19", '
        '"version": "0.14.1", "cpu_available": true, "dense_sa": {"interval": 16}}'
    )
    _write_native_fake(
        binary,
        "wgse-bwa",
        (
            "#!/bin/sh\n"
            'if [ "$1" = "densify-sa" ]; then\n'
            '  if [ "$#" -ne 6 ] || [ "$2" != "-i" ] || [ "$3" != "16" ] '
            '|| [ "$4" != "-t" ] || [ -z "$6" ]; then exit 2; fi\n'
            '  case "$5" in ""|*[!0-9]*) exit 2 ;; esac\n'
            '  if [ "$5" -le 0 ]; then exit 2; fi\n'
            '  case "$6" in -*) exit 2 ;; esac\n'
            "  printf 'built' > \"${6}.wgse-sa16\"\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "capabilities" ] && [ "$2" = "--json" ]; then\n'
            '  if [ "$#" -eq 2 ]; then\n'
            f"    printf '%s\\n' '{caps}'\n"
            "    exit 0\n"
            "  fi\n"
            '  if [ "$#" -eq 3 ] && [ -n "$3" ]; then\n'
            '    case "$3" in -*) exit 2 ;; esac\n'
            f"    printf '%s\\n' '{caps}'\n"
            "    exit 0\n"
            "  fi\n"
            "fi\n"
            "exit 2\n"
        ).encode(),
        (
            "@echo off\n"
            'if "%~1"=="densify-sa" goto densify\n'
            'if "%~1"=="capabilities" goto caps\n'
            "exit /b 2\n"
            ":densify\n"
            'if not "%~2"=="-i" exit /b 2\n'
            'if not "%~3"=="16" exit /b 2\n'
            'if not "%~4"=="-t" exit /b 2\n'
            'if "%~5"=="" exit /b 2\n'
            'for /f "delims=0123456789" %%A in ("%~5") do exit /b 2\n'
            'for /f "delims=0" %%A in ("%~5") do goto densify_t_ok\n'
            "exit /b 2\n"
            ":densify_t_ok\n"
            'if "%~6"=="" exit /b 2\n'
            'set "IDX=%~6"\n'
            'if "%IDX:~0,1%"=="-" exit /b 2\n'
            'if not "%~7"=="" exit /b 2\n'
            '<nul set /p=built> "%~6.wgse-sa16"\n'
            "exit /b 0\n"
            ":caps\n"
            'if not "%~2"=="--json" exit /b 2\n'
            'if not "%~4"=="" exit /b 2\n'
            'if "%~3"=="" goto caps_ok\n'
            'set "IDX=%~3"\n'
            'if "%IDX:~0,1%"=="-" exit /b 2\n'
            ":caps_ok\n"
            f"echo {caps}\n"
            "exit /b 0\n"
        ).encode(),
    )
    monkeypatch.setenv("PATH", f"{binary}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.usefixtures("dense_sa_wgse_bwa")
def test_ref_dense_sa_build_requires_exact_sa_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    for suffix in INDEX_SUFFIXES:
        Path(f"{fasta}{suffix}").write_bytes(b"index")
    sa = Path(f"{fasta}.sa")
    sa.write_bytes(struct.pack("<7Q", 0, 0, 0, 0, 0, 32, 400))
    _offline(monkeypatch, sa, Path(f"{fasta}.amb"))
    args = ["ref", "index", "--dense-sa", "--ref", str(fasta), "--network", "off"]
    target = Path(f"{fasta}.wgse-sa16")

    with monkeypatch.context() as no_approval:
        attempts = _forbid_reads(no_approval, {sa})
        with pytest.raises(SystemExit) as denied:
            main(args)
        assert denied.value.code == 2
        error = capsys.readouterr().err
        assert f"\n  {sa}" in error
        assert "--allow-online-only PATH" in error
        assert not attempts
        assert not target.exists()

    main([*args, "--allow-online-only", str(sa)])

    assert target.read_bytes() == b"built"

    bad_target = tmp_path / "bad_ref.fa"
    bad_out = Path(f"{bad_target}.wgse-sa16")
    import shutil
    import subprocess

    wgse_bwa = shutil.which("wgse-bwa")
    assert wgse_bwa is not None
    bad_run = subprocess.run(
        [wgse_bwa, "densify-sa", "-i", "16", "-t", "00", str(bad_target)],
        check=False,
        capture_output=True,
    )
    assert bad_run.returncode == 2
    assert not bad_out.exists()


def test_ref_dense_sa_list_estimate_guards_online_only_sa_at_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.touch()
    sa = Path(f"{fasta}.sa")
    sa.write_bytes(struct.pack("<7Q", 0, 0, 0, 0, 0, 32, 400))
    _offline(monkeypatch, sa)
    attempts = _forbid_reads(monkeypatch, {sa})

    params = RefListParams(ref=fasta, dense_sa=True)
    # Check admission and then exercise the read guard independently.
    with execution_context.bound(cli_run=True):
        for check in (cli_online_only.check_reference_inputs, list_dense_sa):
            with pytest.raises(
                OnlineOnlyError, match="--allow-online-only PATH"
            ) as denied:
                check(params)
            assert str(denied.value).splitlines()[1:] == [f"  {sa}"]
    assert not attempts


@pytest.mark.usefixtures("dense_sa_wgse_bwa")
def test_ref_dense_sa_list_guards_native_probe_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.touch()
    Path(f"{fasta}.wgse-sa16").touch()
    Path(f"{fasta}.64.bwt").touch()
    sa = Path(f"{fasta}.64.sa")
    dense = Path(f"{fasta}.64.wgse-sa16")
    sa.touch()
    dense.touch()
    _offline(monkeypatch, fasta, sa, dense)
    params = RefListParams(ref=fasta, dense_sa=True)

    def no_index_probe(argv: Sequence[str]) -> None:
        if str(fasta) in argv:
            pytest.fail("wgse-bwa probed an unapproved index")

    with execution_context.bound(cli_run=True), tool_hook(no_index_probe):
        for check in (cli_online_only.check_reference_inputs, list_dense_sa):
            with pytest.raises(
                OnlineOnlyError, match="--allow-online-only PATH"
            ) as denied:
                check(params)
            assert set(str(denied.value).splitlines()[1:]) == {f"  {sa}", f"  {dense}"}


def test_2181_ref_get_url_ignores_online_only_configured_reference_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.http_server import serving
    from wgsextract_cli import api
    from wgsextract_cli.api import RefGetParams
    from wgsextract_cli.api._params import with_config_defaults

    cloud_ref = tmp_path / "cloud_configured.fa"
    cloud_ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    _offline(monkeypatch, cloud_ref)
    attempts = _forbid_reads(monkeypatch, {cloud_ref})

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'reference_fasta = "{cloud_ref.as_posix()}"\nnetwork_mode = "full"\n',
        encoding="utf-8",
    )
    dest = tmp_path / "local_downloaded.fa"
    with serving(data=None, files={"tiny.fa": b">chr1\nACGT\n"}) as http:
        url = http.url_for("tiny.fa")
        with api.scoped_config(cfg):
            filled = with_config_defaults(RefGetParams(url=url, out=dest))
            assert filled.ref is None
            cli_online_only.check_reference_inputs(filled)
            result = api.ref.get(RefGetParams(url=url, out=dest))
            assert result.status == "ok"
    assert dest.read_bytes() == b">chr1\nACGT\n"
    assert not attempts
