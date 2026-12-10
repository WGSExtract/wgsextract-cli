"""Exact per-run CLI approval and the fallback when reference admission is incomplete."""

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.test_online_only_approvals import _offline
from tests.test_online_only_files import _forbid_reads
from wgsextract_cli.api import BamToCramParams, RefVerifyParams
from wgsextract_cli.cli import online_only as cli_online_only
from wgsextract_cli.commands.ref.core_commands import run_verify
from wgsextract_cli.core import dense_suffix_array, execution_context, online_only
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.ref_library.assets import MAX_INDEX_BYTES
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main
from wgsextract_cli.server import job_paths
from wgsextract_cli.server.online_only_approval import approval_keys


def test_check_reference_inputs_skips_admission_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_admission(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Linux does not need cloud-placeholder admission")

    monkeypatch.setattr(cli_online_only, "cloud_placeholders_supported", lambda: False)
    monkeypatch.setattr(job_paths, "online_only_input_entries", unexpected_admission)
    cli_online_only.check_reference_inputs(RefVerifyParams(ref=tmp_path))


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


@needs_tools("samtools")
def test_verify_reference_fasta_refuses_sidecars_after_admission_hits_probe_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    bam = Path(sam_to_bam(["@SQ\tSN:chr1\tLN:4"], tmp_path / "sample.bam"))
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    fasta = hidden / "ref.fa.gz"
    fasta.write_bytes(gzip.compress(b">chr1\nACGT\n"))
    sidecars = {hidden / "ref.dict", hidden / "ref.fa.gz.fai", hidden / "ref.fa.gz.gzi"}
    for sidecar in sidecars:
        sidecar.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"files": {"ref": "hidden/ref.fa.gz"}}).ljust(MAX_INDEX_BYTES + 1),
        encoding="utf-8",
    )
    params = BamToCramParams(input=bam, ref=library)
    _offline(monkeypatch, *sidecars)

    with monkeypatch.context() as patch, execution_context.bound(cli_run=True):
        attempts = _forbid_reads(patch, sidecars | {manifest})
        with online_only.local_reads_only():
            admission = job_paths.online_only_input_entries(
                "bam/to-cram", params, params.to_dict(), None, references_only=True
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
    plain = genomes / "ref.fa"
    plain.write_text(">chr1\nACGT\n", encoding="utf-8")
    run_command(["bgzip", str(plain)])
    fasta = genomes / "ref.fa.gz"
    dictionary = genomes / "ref.dict"
    run_command(["samtools", "faidx", str(fasta)])
    run_command(["samtools", "dict", "-o", str(dictionary), str(fasta)])
    sidecars = {dictionary, genomes / "ref.fa.gz.fai", genomes / "ref.fa.gz.gzi"}
    _offline(monkeypatch, *sidecars)
    params = RefVerifyParams(ref=tmp_path)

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
            run_verify(params)
        for refusal in (early, late):
            assert {f"  {path}" for path in sidecars} <= set(
                str(refusal.value).splitlines()
            )
        assert not attempts

    main(
        [
            "ref",
            "verify",
            "--ref",
            str(tmp_path),
            "--network",
            "off",
            "--json",
            *(f"--allow-online-only={path}" for path in sorted(sidecars)),
        ]
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


def test_ref_dense_sa_delete_does_not_need_fasta_download_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    index = dense_suffix_array.side_file(str(fasta), 16)
    index.touch()
    _offline(monkeypatch, fasta, index)
    attempts = _forbid_reads(monkeypatch, {fasta, index})

    main(["ref", "dense-sa", "--delete", "--ref", str(fasta), "--network", "off"])

    assert fasta.is_file()
    assert not index.exists()
    assert not attempts
