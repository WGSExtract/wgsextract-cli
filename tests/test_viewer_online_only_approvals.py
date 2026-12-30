"""The desktop viewer reads only the online-only files the person approved (#2368)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.online_only_helpers import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _CloudStatKey,
    _forbid_reads,
    _patch_cloud_stats,
)
from tests.test_online_only_files_remaining import _load_viewer_reference_module
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)

_CHR1 = 248_956_422
_ONLINE_ONLY = (FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS, _CLOUD_REPARSE_TAG)


@pytest.fixture(autouse=True)
def viewer_scripts_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = (
        Path(__file__).resolve().parents[1]
        / "gui"
        / "examples"
        / "WGSExtract"
        / "scripts"
    )
    monkeypatch.syspath_prepend(str(scripts))


def _reference(genomes: Path, name: str) -> tuple[Path, Path]:
    fasta = genomes / name
    fasta.write_text(">chr1\n" + "ACGT" * 25 + "\n", encoding="utf-8")
    fai = genomes / f"{name}.fai"
    fai.write_text(f"chr1\t{_CHR1}\t6\t50\t51\n", encoding="utf-8")
    return fasta, fai


def _library(tmp_path: Path) -> tuple[Path, Path]:
    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    config = tmp_path / "config.toml"
    config.write_text(f'reference_library = "{reflib.as_posix()}"\n', encoding="utf-8")
    return genomes, config


def _alignment_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    import viewer_region

    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda name: name
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.metadata.get_bam_header",
        lambda _path: f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:{_CHR1}\n",
    )
    monkeypatch.setattr(
        viewer_region, "choose_initial_locus", lambda *_args, **_kw: "chr1:1-100"
    )


def test_2368_approving_the_track_does_not_let_discovery_read_another_online_only_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2368_track")
    genomes, config = _library(tmp_path)
    _other, other_fai = _reference(genomes, "a_other.fa")
    local, _local_fai = _reference(genomes, "z_local.fa")
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"placeholder-bam")
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(bam.stat()): _ONLINE_ONLY,
            _cloud_stat_key(other_fai.stat()): _ONLINE_ONLY,
        },
    )
    attempts = _forbid_reads(monkeypatch, {other_fai})
    _alignment_tools(monkeypatch)

    approved = [str(bam)]
    result = module.resolve_reference(
        str(bam), str(config), approved_online_only=approved
    )
    assert result["fasta"] == str(local)

    # With no local match, the skipped candidate's index is named, not read.
    (genomes / "z_local.fa.fai").unlink()
    result = module.resolve_reference(
        str(bam), str(config), approved_online_only=approved
    )
    assert result == {
        "problem": "trackOnlineOnly",
        "fileName": other_fai.name,
        "onlineOnlyPaths": [str(other_fai)],
    }
    assert attempts == []


def test_2368_unapproved_selected_reference_is_named_and_approving_it_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2368_selected")
    genomes, config = _library(tmp_path)
    fasta, _fai = _reference(genomes, "hg38.fa")
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"placeholder-bam")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(fasta.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    _alignment_tools(monkeypatch)

    with monkeypatch.context() as mp:
        attempts = _forbid_reads(mp, {fasta})
        problem = module.resolve_reference(str(bam), str(config))
        assert problem == {
            "problem": "trackOnlineOnly",
            "fileName": "hg38.fa",
            "onlineOnlyPaths": [str(fasta)],
        }
        assert attempts == []

    # The request that approves exactly the named files proceeds: no confirm loop.
    opened = module.resolve_reference(
        str(bam), str(config), approved_online_only=problem["onlineOnlyPaths"]
    )
    assert opened == {"fasta": str(fasta), "locus": "chr1:1-100"}


def test_2368_approving_a_vcf_does_not_let_body_sampling_read_other_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import vcf_reference

    module = _load_viewer_reference_module("viewer_reference_2368_vcf")
    genomes, config = _library(tmp_path)
    online, _online_fai = _reference(genomes, "a_online_hg38.fa")
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr1\t{pos}\t.\tA\tG\t.\tPASS\t.\n" for pos in range(1, 13)),
        encoding="utf-8",
    )
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(vcf.stat()): _ONLINE_ONLY,
            _cloud_stat_key(online.stat()): _ONLINE_ONLY,
        },
    )
    sampled: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "view":
            header = (
                "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=header, stderr="")
        if cmd[1] == "faidx":
            sampled.append(cmd[2])
            stdout = "".join(f">{region}\nA\n" for region in cmd[3:])
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda name: name
    )
    monkeypatch.setattr("wgsextract_cli.core.utils.run_command", fake_run)
    monkeypatch.setattr(vcf_reference, "get_tool_path", lambda name: name)
    monkeypatch.setattr(vcf_reference, "run_command", fake_run)

    with monkeypatch.context() as mp:
        attempts = _forbid_reads(mp, {online})
        problem = module.resolve_reference(
            str(vcf), str(config), approved_online_only=[str(vcf)]
        )
        assert problem == {
            "problem": "trackOnlineOnly",
            "fileName": online.name,
            "onlineOnlyPaths": [str(online)],
        }
        assert sampled == []
        assert attempts == []

    approved = [str(vcf), *problem["onlineOnlyPaths"]]
    opened = module.resolve_reference(
        str(vcf), str(config), approved_online_only=approved
    )
    assert sampled == [str(online)]
    assert opened["fasta"] == str(online)


def test_2368_unapproved_sequence_dictionary_is_named_and_approving_it_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2368_dict")
    genomes, config = _library(tmp_path)
    fasta, _fai = _reference(genomes, "hg38.fa")
    m5 = "0" * 32
    dictionary = genomes / "hg38.dict"
    dictionary.write_text(
        f"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:{_CHR1}\tM5:{m5}\n", encoding="utf-8"
    )
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"placeholder-bam")
    _patch_cloud_stats(monkeypatch, {_cloud_stat_key(dictionary.stat()): _ONLINE_ONLY})
    _alignment_tools(monkeypatch)
    # An M5 in the header makes the viewer check the reference's .dict.
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.metadata.get_bam_header",
        lambda _path: f"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:{_CHR1}\tM5:{m5}\n",
    )

    with monkeypatch.context() as mp:
        attempts = _forbid_reads(mp, {dictionary})
        problem = module.resolve_reference(str(bam), str(config))
        assert problem == {
            "problem": "trackOnlineOnly",
            "fileName": dictionary.name,
            "onlineOnlyPaths": [str(dictionary)],
        }
        assert attempts == []

    opened = module.resolve_reference(
        str(bam), str(config), approved_online_only=problem["onlineOnlyPaths"]
    )
    assert opened == {"fasta": str(fasta), "locus": "chr1:1-100"}


def _vcf_header_tools(monkeypatch: pytest.MonkeyPatch, header: str) -> None:
    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda name: name
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.utils.run_command",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=header),
    )


_VCF_HEADER = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"


def test_2368_vcf_detection_may_read_only_approved_files_when_the_folder_is_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import vcf_reference
    from wgsextract_cli.core.ref_library import assets
    from wgsextract_cli.core.ref_library.assets import ReferenceProbe

    module = _load_viewer_reference_module("viewer_reference_2368_folder")
    max_entries = 8
    monkeypatch.setattr(
        assets, "ReferenceProbe", lambda: ReferenceProbe(max_entries=max_entries)
    )
    genomes, config = _library(tmp_path)
    online, online_fai = _reference(genomes, "hg38.fa")
    vcf = tmp_path / "sample.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(online.stat()): _ONLINE_ONLY,
            _cloud_stat_key(online_fai.stat()): _ONLINE_ONLY,
        },
    )
    _vcf_header_tools(monkeypatch, _VCF_HEADER)
    permissions: list[Any] = []

    def fake_identify(*_args: Any, may_read_online_only: Any, **_kw: Any) -> Any:
        permissions.append(may_read_online_only)
        return SimpleNamespace(build=None, naming=None)

    monkeypatch.setattr(vcf_reference, "identify_vcf_reference", fake_identify)
    approved = [str(vcf), str(online), str(online_fai)]

    # The folder can't be listed within bounds, so no file is named to approve,
    # but detection still asks for each file whether the person approved it.
    # With the FASTA and its index, one entry past the bound.
    for number in range(max_entries - 1):
        (genomes / f"notes-{number}.txt").touch()
    result = module.resolve_reference(
        str(vcf), str(config), approved_online_only=approved
    )
    assert result == {"problem": "referenceMissing"}
    [may_read] = permissions
    assert may_read(online) and may_read(online_fai) and may_read(vcf)
    assert not may_read(genomes / "other.fa")


def test_2368_vcf_detection_rechecks_a_reference_that_turns_online_only_after_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import vcf_reference

    module = _load_viewer_reference_module("viewer_reference_2368_sync")
    genomes, config = _library(tmp_path)
    fasta, fai = _reference(genomes, "hg38.fa")
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        _VCF_HEADER
        + "".join(f"chr1\t{pos}\t.\tA\tG\t.\tPASS\t.\n" for pos in range(1, 13)),
        encoding="utf-8",
    )
    online_only: dict[_CloudStatKey, tuple[int, int]] = {}
    _patch_cloud_stats(monkeypatch, online_only)
    sampled: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=_VCF_HEADER, stderr="")
        if cmd[1] == "faidx":
            sampled.append(cmd[2])
            stdout = "".join(f">{region}\nA\n" for region in cmd[3:])
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(
        "wgsextract_cli.core.dependencies.get_tool_path", lambda name: name
    )
    monkeypatch.setattr("wgsextract_cli.core.utils.run_command", fake_run)
    monkeypatch.setattr(vcf_reference, "get_tool_path", lambda name: name)
    monkeypatch.setattr(vcf_reference, "run_command", fake_run)
    list_folder = module._detection_blockers
    read_attempts: list[list[str]] = []

    def listing_then_cloud_sync(*args: Any) -> Any:
        # Cloud sync makes the reference online-only between the listing,
        # which found nothing to approve, and detection's reads.
        blockers = list_folder(*args)
        assert blockers == []
        online_only.update(
            {
                _cloud_stat_key(fasta.stat()): _ONLINE_ONLY,
                _cloud_stat_key(fai.stat()): _ONLINE_ONLY,
            }
        )
        read_attempts.append(_forbid_reads(monkeypatch, {fasta, fai}))
        # The library lookup sampled the then-local reference; count only after.
        sampled.clear()
        return blockers

    monkeypatch.setattr(module, "_detection_blockers", listing_then_cloud_sync)

    result = module.resolve_reference(str(vcf), str(config), approved_online_only=[])
    assert sampled == []
    assert read_attempts == [[]]
    assert "fasta" not in result


def test_2368_a_problem_never_names_more_files_than_one_request_may_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2368_cap")
    genomes, config = _library(tmp_path)
    fasta, _fai = _reference(genomes, "hg38.fa")
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"placeholder-bam")
    _patch_cloud_stats(monkeypatch, {_cloud_stat_key(fasta.stat()): _ONLINE_ONLY})
    _alignment_tools(monkeypatch)
    earlier = [str(tmp_path / f"approved-{n}.fa") for n in range(64)]

    # Earlier approvals stay in the retry, so naming one more file would make
    # the retry carry 65 approvals, past viewer-context.ts's cap of 64.
    assert module.resolve_reference(
        str(bam), str(config), approved_online_only=earlier
    ) == {"problem": "onlineOnlyTooMany"}
    assert module.resolve_reference(
        str(bam), str(config), approved_online_only=earlier[1:]
    ) == {
        "problem": "trackOnlineOnly",
        "fileName": fasta.name,
        "onlineOnlyPaths": [str(fasta)],
    }


def test_2368_naming_files_past_the_viewers_output_limit_reports_too_many(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from wgsextract_cli.core import vcf_reference

    module = _load_viewer_reference_module("viewer_reference_2368_output")
    _vcf_header_tools(monkeypatch, _VCF_HEADER)
    monkeypatch.setattr(
        vcf_reference,
        "identify_vcf_reference",
        lambda *_args, **_kw: SimpleNamespace(build=None, naming=None),
    )
    online_only: dict[_CloudStatKey, tuple[int, int]] = {}
    _patch_cloud_stats(monkeypatch, online_only)

    def problem_for(folder: str, prefix: str) -> tuple[dict[str, Any], int]:
        # 32 online-only FASTAs and their indexes: 64 files, as many as one
        # request may approve.
        genomes, config = _library(tmp_path / folder)
        for number in range(32):
            for file in _reference(genomes, f"{prefix}-{number:02d}.fa"):
                online_only[_cloud_stat_key(file.stat())] = _ONLINE_ONLY
        vcf = genomes.parent / "sample.vcf"
        vcf.write_text(_VCF_HEADER, encoding="utf-8")
        module.main([str(vcf), str(config)])
        printed = capsys.readouterr().out
        return json.loads(printed), len(printed.encode("utf-8"))

    short, _size = problem_for("short", "hg38")
    assert short["problem"] == "trackOnlineOnly"
    assert len(short["onlineOnlyPaths"]) == 64

    # json.dumps escapes each "é" to six bytes, so naming these 64 files would
    # print more than openLibraryViewer's 65,536 bytes of stdout.
    long_named, size = problem_for("long", "é" * 100)
    assert long_named == {"problem": "onlineOnlyTooMany"}
    assert size <= module.MAX_RESPONSE_BYTES


def test_2368_approving_a_case_different_path_does_not_approve_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2368_case")
    fai = tmp_path / "hg38.fa.fai"
    fai.write_text("chr1\t100\t6\t50\t51\n", encoding="utf-8")
    other_case = tmp_path / "HG38.fa.fai"
    if other_case.exists():
        pytest.skip("Needs a case-sensitive filesystem, where HG38 is another file.")
    _patch_cloud_stats(monkeypatch, {_cloud_stat_key(fai.stat()): _ONLINE_ONLY})

    approvals = module.OnlineOnlyApprovals([str(other_case)])
    assert approvals.unapproved([fai]) == [fai]
    assert module.OnlineOnlyApprovals([str(fai)]).unapproved([fai]) == []


def test_2368_script_takes_each_approved_path_from_its_own_argument(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2368_argv")
    calls: list[tuple[Any, ...]] = []

    def fake_resolve(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((*args, kwargs))
        return {"problem": "referenceMissing"}

    monkeypatch.setattr(module, "resolve_reference", fake_resolve)
    module.main(
        [
            "/data/sample.bam",
            "/cfg/config.toml",
            "--approved-online-only",
            "C:\\Users\\me\\refs\\-odd, name.fa",
            "--mito-origin",
            "--approved-online-only",
            "/refs/-odd, name.fa.fai",
        ]
    )
    assert calls == [
        (
            "/data/sample.bam",
            "/cfg/config.toml",
            {
                "mito": True,
                "approved_online_only": [
                    "C:\\Users\\me\\refs\\-odd, name.fa",
                    "/refs/-odd, name.fa.fai",
                ],
            },
        )
    ]
    assert json.loads(capsys.readouterr().out) == {"problem": "referenceMissing"}


def test_2404_script_reads_approved_paths_from_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2404_file")
    calls: list[tuple[Any, ...]] = []

    def fake_resolve(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((*args, kwargs))
        return {"problem": "referenceMissing"}

    monkeypatch.setattr(module, "resolve_reference", fake_resolve)
    file_paths = [
        "C:\\Users\\me\\refs\\-odd, name.fa",
        "/refs/line\nbreak.fa.fai",
        "/refs/café.fa",
    ]
    approvals_file = tmp_path / "approvals.json"
    approvals_file.write_text(json.dumps(file_paths), encoding="utf-8")

    module.main(
        [
            "/data/sample.bam",
            "/cfg/config.toml",
            "--mito-origin",
            "--approved-online-only",
            "/refs/inline.fa",
            "--approved-online-only-file",
            str(approvals_file),
        ]
    )
    assert calls == [
        (
            "/data/sample.bam",
            "/cfg/config.toml",
            {
                "mito": True,
                "approved_online_only": ["/refs/inline.fa", *file_paths],
            },
        )
    ]
    assert json.loads(capsys.readouterr().out) == {"problem": "referenceMissing"}


def test_2404_approval_file_carries_64_long_windows_paths_within_cmdline_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_viewer_reference_module("viewer_reference_2404_windows_budget")
    seen: list[list[str]] = []

    def fake_resolve(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(list(kwargs["approved_online_only"]))
        return {"fasta": "C:\\refs\\hg38.fa", "locus": "chr1:1-100"}

    monkeypatch.setattr(module, "resolve_reference", fake_resolve)
    long_dir = (
        "C:\\Users\\researcher\\OneDrive - University Medical Center\\"
        "WGSExtract\\reference\\genomes\\" + "nested-reference-archive\\" * 16
    )
    long_paths: list[str] = []
    for index in range(32):
        stem = f"hg38-reference-{index:02d}-"
        pad = "x" * max(1, 533 - len(long_dir) - len(stem) - len(".fa"))
        fasta = f"{long_dir}{stem}{pad}.fa"
        long_paths.extend([fasta, f"{fasta}.fai"])
    assert len(long_paths) == 64
    assert all(530 <= len(p) <= 545 for p in long_paths)
    # Passing these inline as --approved-online-only PATH pairs would exceed Windows's 32,767-char limit.
    inline_cmdline = " ".join(f"--approved-online-only {p}" for p in long_paths)
    assert len(inline_cmdline) > 32_767

    approvals_file = tmp_path / "approvals.json"
    approvals_file.write_text(json.dumps(long_paths), encoding="utf-8")
    argv = [
        "C:\\in\\sample.bam",
        "C:\\cfg\\config.toml",
        "--approved-online-only-file",
        str(approvals_file),
    ]
    assert len(" ".join(argv)) < 2_000

    module.main(argv)
    assert seen == [long_paths]
    assert json.loads(capsys.readouterr().out) == {
        "fasta": "C:\\refs\\hg38.fa",
        "locus": "chr1:1-100",
    }


def test_2404_approval_file_proceeds_and_keeps_64_path_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from wgsextract_cli.core import vcf_reference

    module = _load_viewer_reference_module("viewer_reference_2404_caps")
    genomes, config = _library(tmp_path)
    online_only: dict[_CloudStatKey, tuple[int, int]] = {}
    _patch_cloud_stats(monkeypatch, online_only)
    _vcf_header_tools(monkeypatch, _VCF_HEADER)
    monkeypatch.setattr(
        vcf_reference,
        "identify_vcf_reference",
        lambda *_args, **_kw: SimpleNamespace(build=None, naming=None),
    )
    for number in range(32):
        for file in _reference(genomes, f"hg38-{number:02d}.fa"):
            online_only[_cloud_stat_key(file.stat())] = _ONLINE_ONLY
    vcf = genomes.parent / "sample.vcf"
    vcf.write_text(_VCF_HEADER, encoding="utf-8")

    # First run discloses all 64 online-only files.
    module.main([str(vcf), str(config)])
    problem = json.loads(capsys.readouterr().out)
    assert problem["problem"] == "trackOnlineOnly"
    assert len(problem["onlineOnlyPaths"]) == 64

    # Retrying with the 64 paths in --approved-online-only-file leaves no unapproved files.
    approvals_file = tmp_path / "approvals.json"
    approvals_file.write_text(json.dumps(problem["onlineOnlyPaths"]), encoding="utf-8")
    module.main(
        [str(vcf), str(config), "--approved-online-only-file", str(approvals_file)]
    )
    assert json.loads(capsys.readouterr().out) == {"problem": "referenceMissing"}

    # One more unapproved online-only file still hits the 64-path cap.
    extra_fasta, _extra_fai = _reference(genomes, "hg38-extra.fa")
    online_only[_cloud_stat_key(extra_fasta.stat())] = _ONLINE_ONLY
    module.main(
        [str(vcf), str(config), "--approved-online-only-file", str(approvals_file)]
    )
    assert json.loads(capsys.readouterr().out) == {"problem": "onlineOnlyTooMany"}


def test_2404_invalid_approval_file_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    module = _load_viewer_reference_module("viewer_reference_2404_invalid")
    called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(module, "resolve_reference", fail_if_called)

    cases: list[Path] = [tmp_path / "missing.json"]
    for name, content in [
        ("bad-json.json", "{not-json"),
        ("not-list.json", json.dumps({"path": "/a"})),
        ("empty-entry.json", json.dumps(["/a", ""])),
        ("non-string.json", json.dumps(["/a", 42])),
        ("nul-entry.json", json.dumps(["/a\x00b"])),
        (
            "too-many.json",
            json.dumps([f"/refs/f{i}.fa" for i in range(66)]),
        ),
        (
            "too-large.json",
            json.dumps(["/" + "a" * module.MAX_APPROVAL_FILE_BYTES]),
        ),
    ]:
        bad = tmp_path / name
        bad.write_text(content, encoding="utf-8")
        cases.append(bad)

    if hasattr(os, "O_NOFOLLOW"):
        target = tmp_path / "target.json"
        target.write_text(json.dumps(["/refs/hg38.fa"]), encoding="utf-8")
        link = tmp_path / "link.json"
        link.symlink_to(target)
        cases.append(link)

    for bad_path in cases:
        with pytest.raises(SystemExit) as exc:
            module.main(
                [
                    "/data/sample.bam",
                    "/cfg/config.toml",
                    "--approved-online-only-file",
                    str(bad_path),
                ]
            )
        assert exc.value.code != 0
    assert not called


def test_3066_script_reports_that_the_cli_needs_an_update(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_viewer_reference_module("viewer_reference_3066")
    import viewer_region

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise viewer_region.CliUpdateRequired("Update the CLI.")

    monkeypatch.setattr(module, "resolve_reference", refuse)
    module.main(["sample.bam", "config.toml"])
    assert json.loads(capsys.readouterr().out) == {"problem": "cliUpdateRequired"}
