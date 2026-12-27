"""A Library link must not change where a lab file's outputs are saved."""

import json
import shutil
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.cli_helpers import run_wgsextract
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_build_vcf
from tests.server_helpers import _serve
from wgsextract_cli.api.vcf import VcfExportParams, export
from wgsextract_cli.core import users_workspace
from wgsextract_cli.core.config import output_directory, scoped_config, settings
from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry
from wgsextract_cli.main import main

try:
    import pysam as _pysam
except ImportError:
    _pysam = None


@dataclass(frozen=True)
class _SharedDaemonEnv:
    base: Path
    workspace: Path
    library: Path
    config: Path
    configured: Path | None
    chosen: Path
    folder_a: Path
    labs: Path
    client: Any


def _remove_tree(path: Path) -> None:
    """Remove a per-test tree strictly, ignoring only an already-absent path."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


def _clear_dir(directory: Path) -> None:
    """Remove all entries inside a shared output directory without suppressing errors."""
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    for item in entries:
        if item.is_dir() and not item.is_symlink():
            _remove_tree(item)
        else:
            item.unlink(missing_ok=True)


def _write_minimal_bam(dest: Path) -> Path:
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 200}],
        }
        with _pysam.AlignmentFile(str(dest), "wb", header=header) as handle:
            seg = _pysam.AlignedSegment(handle.header)
            seg.query_name = "read1"
            seg.flag = 0
            seg.reference_id = 0
            seg.reference_start = 10
            seg.mapping_quality = 60
            seg.cigar = ((0, 5),)
            seg.query_sequence = "AAAAA"
            seg.query_qualities = _pysam.qualitystring_to_array("IIIII")
            handle.write(seg)
        _pysam.index(str(dest))
        return dest
    return Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:200",
                "read1\t0\tchr1\t11\t60\t5M\t*\t0\t0\tAAAAA\tIIIII",
            ],
            dest,
        )
    )


@pytest.fixture(scope="module")
def _default_layout(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("catalogued-default")
    workspace = base / "workspace"
    library = workspace / "MyGenomes"
    library.mkdir(parents=True)
    chosen = base / "chosen"
    chosen.mkdir()
    folder_a = base / "folder_a"
    folder_a.mkdir()
    labs = base / "labs"
    labs.mkdir()
    config = base / "config.toml"
    config.write_text(
        state_directory_setting(base)
        + f"mygenomes_library = {json.dumps(library.as_posix())}\n",
        encoding="utf-8",
    )
    return {
        "base": base,
        "workspace": workspace,
        "library": library,
        "chosen": chosen,
        "folder_a": folder_a,
        "labs": labs,
        "config": config,
    }


@pytest.fixture(scope="module")
def _default_server(
    _default_layout: dict[str, Path],
) -> Iterator[_SharedDaemonEnv]:
    base = _default_layout["base"]
    srv_dir = base / "srv-default"
    srv_dir.mkdir()
    with ExitStack() as stack:
        with scoped_config(_default_layout["config"]):
            client = stack.enter_context(
                _serve(srv_dir, [base], mygenomes_root=_default_layout["library"])
            )
        yield _SharedDaemonEnv(
            base=base,
            workspace=_default_layout["workspace"],
            library=_default_layout["library"],
            config=_default_layout["config"],
            configured=None,
            chosen=_default_layout["chosen"],
            folder_a=_default_layout["folder_a"],
            labs=_default_layout["labs"],
            client=client,
        )


@pytest.fixture(scope="module")
def _restricted_server(
    _default_layout: dict[str, Path],
) -> Iterator[_SharedDaemonEnv]:
    base = _default_layout["base"]
    srv_dir = base / "srv-restricted"
    srv_dir.mkdir()
    roots = [
        _default_layout["library"],
        _default_layout["chosen"],
        _default_layout["folder_a"],
    ]
    with ExitStack() as stack:
        with scoped_config(_default_layout["config"]):
            client = stack.enter_context(
                _serve(srv_dir, roots, mygenomes_root=_default_layout["library"])
            )
        yield _SharedDaemonEnv(
            base=base,
            workspace=_default_layout["workspace"],
            library=_default_layout["library"],
            config=_default_layout["config"],
            configured=None,
            chosen=_default_layout["chosen"],
            folder_a=_default_layout["folder_a"],
            labs=_default_layout["labs"],
            client=client,
        )


@pytest.fixture(scope="module")
def _settings_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[_SharedDaemonEnv]:
    base = tmp_path_factory.mktemp("catalogued-settings")
    workspace = base / "workspace"
    library = workspace / "MyGenomes"
    library.mkdir(parents=True)
    configured = base / "settings"
    configured.mkdir()
    chosen = base / "chosen"
    chosen.mkdir()
    folder_a = base / "folder_a"
    folder_a.mkdir()
    labs = base / "labs"
    labs.mkdir()
    config = base / "config.toml"
    config.write_text(
        state_directory_setting(base)
        + f"mygenomes_library = {json.dumps(library.as_posix())}\n"
        f"output_directory = {json.dumps(configured.as_posix())}\n",
        encoding="utf-8",
    )
    srv_dir = base / "srv-settings"
    srv_dir.mkdir()
    with ExitStack() as stack:
        with scoped_config(config):
            client = stack.enter_context(
                _serve(srv_dir, [base], mygenomes_root=library)
            )
        yield _SharedDaemonEnv(
            base=base,
            workspace=workspace,
            library=library,
            config=config,
            configured=configured,
            chosen=chosen,
            folder_a=folder_a,
            labs=labs,
            client=client,
        )


def test_catalogued_lab_input_keeps_outputs_beside_original(tmp_path, monkeypatch):
    lab = tmp_path / "lab"
    lab.mkdir()
    source = lab / "sample.bam"
    source.touch()
    library = tmp_path / "workspace" / "MyGenomes"
    folder = library / "sample"
    folder.mkdir(parents=True)
    Entry(
        "sample", folder, "Sample", files=[CatalogFile(source, "alignment", "lab")]
    ).save()
    monkeypatch.setitem(settings, "mygenomes_library", str(library))
    monkeypatch.delitem(settings, "output_directory", raising=False)

    assert Path(output_directory([source])) == lab / "WGSEv6"


@pytest.mark.parametrize("layer", ["cli", "api", "server"])
@pytest.mark.parametrize("choice", ["default", "settings", "per-run", "read-only"])
def test_cli_api_server_output_location_contract(
    layer,
    choice,
    tmp_path,
    monkeypatch,
    capsys,
    request: pytest.FixtureRequest,
):
    if choice == "read-only" and sys.platform == "win32":
        pytest.skip("Windows chmod does not revoke directory writes")
    with ExitStack() as cleanup:
        server_env: _SharedDaemonEnv | None = None
        if layer == "server":
            fixture_name = (
                "_settings_server"
                if choice in {"settings", "per-run"}
                else "_default_server"
            )
            server_env = request.getfixturevalue(fixture_name)
            case_root = server_env.labs / f"contract-{choice}-{uuid4().hex[:8]}"
            cleanup.callback(_remove_tree, case_root)
            lab = case_root / "lab"
            lab.mkdir(parents=True)
            requested = case_root / "explicit"
            workspace = server_env.workspace
            library = server_env.library
            configured = server_env.configured or (case_root / "settings")
            if choice == "settings" and server_env.configured is not None:
                cleanup.callback(_clear_dir, server_env.configured)
            config = server_env.config
            entry_id = f"sample-{choice}-{uuid4().hex[:8]}"
            entry_dir = library / entry_id
            cleanup.callback(_remove_tree, entry_dir)
            entry_dir.mkdir(parents=True)
        else:
            lab = tmp_path / "lab"
            lab.mkdir()
            requested = tmp_path / "explicit"
            workspace = tmp_path / "workspace"
            library = workspace / "MyGenomes"
            configured = tmp_path / "settings"
            config = tmp_path / "config.toml"
            config.write_text(
                state_directory_setting(tmp_path)
                + f"mygenomes_library = {json.dumps(library.as_posix())}\n"
                + (
                    f"output_directory = {json.dumps(configured.as_posix())}\n"
                    if choice in {"settings", "per-run"}
                    else ""
                ),
                encoding="utf-8",
            )
            entry_id = "sample"
            entry_dir = library / entry_id
            entry_dir.mkdir(parents=True)
        vcf = write_build_vcf(lab / "sample.vcf")
        original = vcf.read_bytes()
        Entry(
            entry_id, entry_dir, "Sample", files=[CatalogFile(vcf, "vcf", "lab")]
        ).save()
        monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
        expected = {
            "default": lab / "WGSEv6",
            "settings": configured,
            "per-run": requested,
            "read-only": None,
        }[choice]
        params = {"vcf_input": str(vcf)}
        if choice == "per-run":
            params["outdir"] = str(requested)
        with scoped_config(config):
            # A real read-only directory, including under privileged POSIX test users.
            if choice == "read-only":
                cleanup.callback(lab.chmod, 0o755)
                lab.chmod(0o555)
            if layer == "cli":
                flags = ["--outdir", str(requested)] if choice == "per-run" else []
                if choice == "read-only":
                    with pytest.raises(SystemExit) as exited:
                        main(
                            [
                                "--config",
                                str(config),
                                "vcf",
                                "export",
                                "--vcf-input",
                                str(vcf),
                                *flags,
                            ]
                        )
                    assert exited.value.code != 0
                    assert "isn't writable" in capsys.readouterr().err
                else:
                    run_wgsextract(
                        "--config",
                        str(config),
                        "vcf",
                        "export",
                        "--vcf-input",
                        str(vcf),
                        *flags,
                    )
            elif layer == "api":
                outcome = export(VcfExportParams(**params), check=False)
                if choice == "read-only":
                    assert outcome.status == "failed"
                    assert outcome.error is not None
                    assert outcome.error.code == "output_not_writable"
                    assert "isn't writable" in outcome.error.message
                else:
                    assert outcome.status == "ok"
            else:
                assert server_env is not None
                client = server_env.client
                status, check = client.request(
                    "POST", "/estimate", {"op": "vcf/export", "params": params}
                )
                if choice == "read-only":
                    assert status == 200 and not check["ready"], check
                    assert any(
                        issue["code"] == "output_not_writable"
                        and issue["field"] == "outdir"
                        and issue.get("path") == str(lab)
                        and "isn't writable" in issue["message"]
                        for issue in check["diagnostics"]
                    ), check
                    refused_status, refused = client.request(
                        "POST", "/ops/vcf/export", params
                    )
                    assert refused_status == 403, refused
                    assert refused["error"]["code"] == "output_not_writable"
                    assert "isn't writable" in refused["error"]["message"]
                else:
                    assert status == 200 and check["ready"], check
                    assert Path(check["params"]["outdir"]) == expected
                    status, job = client.request("POST", "/ops/vcf/export", params)
                    assert status == 202, job
                    client.events(job["id"])
                    status, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
                    assert status == 200 and saved["status"] == "succeeded", saved
                    assert Path(saved["params"]["outdir"]) == expected
            assert vcf.read_bytes() == original
            assert not (workspace / "output").exists()
            if choice == "read-only":
                assert not (lab / "WGSEv6").exists()
            else:
                assert expected is not None and list(expected.glob("*.tsv"))


def test_catalogued_output_refuses_until_the_lab_folder_is_allowed(
    _restricted_server: _SharedDaemonEnv,
    _default_server: _SharedDaemonEnv,
    monkeypatch,
):
    case_id = uuid4().hex[:8]
    with ExitStack() as cleanup:
        lab = _default_server.labs / f"refuse-{case_id}"
        cleanup.callback(_remove_tree, lab)
        lab.mkdir(parents=True)
        source = write_build_vcf(lab / "sample.vcf")
        workspace = _default_server.workspace
        library = _default_server.library
        chosen = _default_server.chosen / f"chosen-{case_id}"
        cleanup.callback(_remove_tree, chosen)
        chosen.mkdir(parents=True)
        entry_id = f"refuse-{case_id}"
        entry = library / entry_id
        cleanup.callback(_remove_tree, entry)
        entry.mkdir(parents=True)
        Entry(
            entry_id, entry, "Sample", files=[CatalogFile(source, "vcf", "lab")]
        ).save()
        monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
        params = {"vcf_input": str(source)}
        with scoped_config(_default_server.config):
            client = _restricted_server.client
            est_status, check = client.request(
                "POST", "/estimate", {"op": "vcf/export", "params": params}
            )
            assert est_status == 200 and not check["ready"], check
            assert any(
                issue["code"] == "path_not_allowed"
                and issue["field"] == "outdir"
                and issue.get("path") == str(lab)
                and "isn't in your allowed folders" in issue["message"]
                for issue in check["diagnostics"]
            ), check

            status, refused = client.request("POST", "/ops/vcf/export", params)
            assert status == 403 and refused["error"]["code"] == "path_not_allowed"
            assert "isn't in your allowed folders" in refused["error"]["message"]

            explicit_status, explicit = client.request(
                "POST", "/ops/vcf/export", {**params, "outdir": str(lab / "WGSEv6")}
            )
            assert (
                explicit_status == 403
                and explicit["error"]["code"] == "path_not_allowed"
            )
            assert not (lab / "WGSEv6").exists()
            assert not (workspace / "output").exists()

            # Choosing an explicitly allowed output folder succeeds without widening access.
            ok_status, ok_job = client.request(
                "POST",
                "/ops/vcf/export?wait=30&full=1",
                {**params, "outdir": str(chosen)},
            )
            assert ok_status == 200 and ok_job["status"] == "succeeded", ok_job
            assert Path(ok_job["params"]["outdir"]) == chosen

            client = _default_server.client
            est_status, check = client.request(
                "POST", "/estimate", {"op": "vcf/export", "params": params}
            )
            assert est_status == 200 and check["ready"], check
            assert Path(check["params"]["outdir"]) == lab / "WGSEv6"
            status, job = client.request("POST", "/ops/vcf/export", params)
            assert status == 202, job
            client.events(job["id"])
            _, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
            assert saved["status"] == "succeeded", saved
            assert Path(saved["params"]["outdir"]) == lab / "WGSEv6"


def test_queued_output_directory_cannot_be_replaced_with_an_external_link(tmp_path):
    lab = tmp_path / "lab"
    lab.mkdir()
    vcf = write_build_vcf(lab / "sample.vcf")
    external = tmp_path / "external"
    external.mkdir()
    probe = tmp_path / "link-probe"
    try:
        probe.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("directory links are unavailable")
    probe.unlink()
    # Occupy the single analysis slot through the worker's control pipe.
    # The second request runs through the actual worker after the holder stops.
    worker = [
        sys.executable,
        "-c",
        """
import json, sys
from wgsextract_cli.server.worker import _private_pipes, _run
control, out = _private_pipes()
request = json.loads(control.readline())
if request["op"] == "dev/fake-data":
    control.readline()
else:
    sys.exit(_run(request, control, out))
""",
    ]
    destination = lab / "WGSEv6"
    with _serve(tmp_path, [lab], worker_command=worker) as client:
        _, holder = client.request(
            "POST",
            "/ops/dev/fake-data",
            {"outdir": str(lab / "hold")},
        )
        status, job = client.request(
            "POST",
            "/ops/vcf/export",
            {"vcf_input": str(vcf)},
        )
        assert status == 202 and job["status"] == "queued", job
        destination.symlink_to(external, target_is_directory=True)
        client.request("DELETE", f"/jobs/{holder['id']}")
        client.events(job["id"])
        _, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
        assert (
            saved["status"] == "failed" and saved["error"]["code"] == "path_not_allowed"
        ), saved
        assert not list(external.iterdir())


def test_comprehensive_estimate_accepts_a_primary_lab_vcf_without_outdir(
    _default_server: _SharedDaemonEnv,
):
    case_dir = _default_server.labs / f"comprehensive-{uuid4().hex[:8]}"
    with ExitStack() as cleanup:
        cleanup.callback(_remove_tree, case_dir)
        case_dir.mkdir(parents=True)
        source = write_build_vcf(case_dir / "sample.vcf")
        status, check = _default_server.client.request(
            "POST",
            "/estimate",
            {"op": "workflow/run", "params": {"vcf_inputs": [str(source)]}},
        )
        assert (
            status == 200 and Path(check["params"]["outdir"]) == case_dir / "WGSEv6"
        ), check


@needs_htslib
def test_guided_fastq_export_refuses_symlinked_bare_output_file(tmp_path):
    lab = tmp_path / "lab"
    lab.mkdir()
    bam = _write_minimal_bam(lab / "sample.bam")
    external = tmp_path / "external"
    external.mkdir()
    outside_target = external / "escaped.fastq.gz"
    probe = tmp_path / "link-probe"
    try:
        probe.symlink_to(outside_target)
    except OSError:
        pytest.skip("file symlinks are unavailable")
    probe.unlink()

    config = tmp_path / "config.toml"
    config.write_text("atomic_outputs = false\n", encoding="utf-8")

    # 1. Admission-time refusal when the bare output filename is already a symlink.
    admit_id = str(uuid4())
    admit_run = lab / "WGSEv6" / f"convert-{admit_id}"
    admit_run.mkdir(parents=True)
    (admit_run / "unpaired.fastq.gz").symlink_to(outside_target)
    admit_headers = {
        "X-WGSE-Origin": '{"surface":"guided"}',
        "X-WGSE-Job-ID": admit_id,
    }
    admit_params = {
        "to": "fastq",
        "input": str(bam),
        "se": "unpaired.fastq.gz",
        "network": "off",
        "threads": 1,
    }
    with scoped_config(config), _serve(tmp_path, [lab]) as client:
        status, refused = client.request(
            "POST", "/ops/reads/convert", admit_params, headers=admit_headers
        )
        assert status == 403 and refused["error"]["code"] == "path_not_allowed", refused
        assert not outside_target.exists()

        paired_id = str(uuid4())
        paired_run = lab / "WGSEv6" / f"convert-{paired_id}"
        paired_run.mkdir(parents=True)
        (paired_run / "custom_r1.fastq.gz").symlink_to(outside_target)
        status, refused = client.request(
            "POST",
            "/ops/reads/convert",
            {
                "to": "fastq",
                "input": str(bam),
                "r1": "custom_r1.fastq.gz",
                "r2": "custom_r2.fastq.gz",
                "network": "off",
                "threads": 1,
            },
            headers={
                "X-WGSE-Origin": '{"surface":"guided"}',
                "X-WGSE-Job-ID": paired_id,
            },
        )
        assert status == 403 and refused["error"]["code"] == "path_not_allowed", refused
        assert not outside_target.exists()

    # 2. Execution-time refusal when the symlink is placed while the job is queued.
    worker = [
        sys.executable,
        "-c",
        """
import json, sys
from wgsextract_cli.server.worker import _private_pipes, _run
control, out = _private_pipes()
request = json.loads(control.readline())
if request["op"] == "dev/fake-data":
    control.readline()
else:
    sys.exit(_run(request, control, out))
""",
    ]
    queued_id = str(uuid4())
    queued_run = lab / "WGSEv6" / f"convert-{queued_id}"
    queued_headers = {
        "X-WGSE-Origin": '{"surface":"guided"}',
        "X-WGSE-Job-ID": queued_id,
    }
    with (
        scoped_config(config),
        _serve(tmp_path, [lab], worker_command=worker) as client,
    ):
        _, holder = client.request(
            "POST", "/ops/dev/fake-data", {"outdir": str(lab / "hold")}
        )
        status, job = client.request(
            "POST", "/ops/reads/convert", admit_params, headers=queued_headers
        )
        assert status == 202 and job["status"] == "queued", job
        queued_run.mkdir(parents=True)
        (queued_run / "unpaired.fastq.gz").symlink_to(outside_target)
        client.request("DELETE", f"/jobs/{holder['id']}")
        client.events(job["id"])
        _, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
        assert (
            saved["status"] == "failed" and saved["error"]["code"] == "path_not_allowed"
        ), saved
        assert not outside_target.exists()


@pytest.mark.parametrize(
    ("op", "extra_params", "prefix"),
    [
        ("reads/extract", {"region": "ymt"}, "yfull"),
        ("consensus/cfasta", {}, "cfasta"),
    ],
)
@pytest.mark.parametrize("choice", ["default", "settings"])
def test_guided_yfull_and_cfasta_isolate_per_run_directories(
    op, extra_params, prefix, choice, request: pytest.FixtureRequest
):
    server_env: _SharedDaemonEnv = request.getfixturevalue(
        "_settings_server" if choice == "settings" else "_default_server"
    )
    lab = server_env.labs / f"guided-{choice}-{prefix}-{uuid4().hex[:8]}"
    with ExitStack() as cleanup:
        cleanup.callback(_remove_tree, lab)
        lab.mkdir(parents=True)
        source = lab / "sample.bam"
        source.write_bytes(b"")
        expected_root = (
            server_env.configured
            if choice == "settings" and server_env.configured is not None
            else lab / "WGSEv6"
        )
        first_id, second_id = str(uuid4()), str(uuid4())
        outdirs = []
        for job_id in (first_id, second_id):
            status, check = server_env.client.request(
                "POST",
                "/estimate",
                {"op": op, "params": {"input": str(source), **extra_params}},
                headers={
                    "X-WGSE-Origin": '{"surface":"guided"}',
                    "X-WGSE-Job-ID": job_id,
                },
            )
            assert status == 200, check
            outdirs.append(Path(check["params"]["outdir"]))
        assert outdirs == [
            expected_root / f"{prefix}-{first_id}",
            expected_root / f"{prefix}-{second_id}",
        ]
        assert outdirs[0] != outdirs[1]


def test_vcf_export_unallowed_lab_folder_names_overriding_vcf_folder(
    _restricted_server: _SharedDaemonEnv,
    _default_server: _SharedDaemonEnv,
    monkeypatch,
):
    case_id = uuid4().hex[:8]
    with ExitStack() as cleanup:
        folder_a = _default_server.folder_a / f"case-{case_id}"
        cleanup.callback(_remove_tree, folder_a)
        folder_a.mkdir(parents=True)
        folder_b = _default_server.labs / f"folder-b-{case_id}"
        cleanup.callback(_remove_tree, folder_b)
        folder_b.mkdir(parents=True)
        bam_a = folder_a / "sample.bam"
        bam_a.write_bytes(b"")
        vcf_b = write_build_vcf(folder_b / "sample.vcf")
        workspace = _default_server.workspace
        library = _default_server.library
        entry_id = f"override-{case_id}"
        entry = library / entry_id
        cleanup.callback(_remove_tree, entry)
        entry.mkdir(parents=True)
        Entry(
            entry_id, entry, "Sample", files=[CatalogFile(vcf_b, "vcf", "lab")]
        ).save()
        monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
        params = {"input": str(bam_a), "vcf_input": str(vcf_b)}

        with scoped_config(_default_server.config):
            client = _restricted_server.client
            est_status, check = client.request(
                "POST", "/estimate", {"op": "vcf/export", "params": params}
            )
            assert est_status == 200 and not check["ready"], check
            assert any(
                issue["code"] == "path_not_allowed"
                and issue["field"] == "outdir"
                and issue.get("path") == str(folder_b)
                and str(folder_b) in issue["message"]
                for issue in check["diagnostics"]
            ), check

            status, refused = client.request("POST", "/ops/vcf/export", params)
            assert status == 403 and refused["error"]["code"] == "path_not_allowed"
            assert str(folder_b) in refused["error"]["message"]
            assert not (folder_a / "WGSEv6").exists()
            assert not (folder_b / "WGSEv6").exists()

            client = _default_server.client
            est_status, check = client.request(
                "POST", "/estimate", {"op": "vcf/export", "params": params}
            )
            assert est_status == 200 and check["ready"], check
            assert Path(check["params"]["outdir"]) == folder_b / "WGSEv6"
            status, job = client.request(
                "POST", "/ops/vcf/export?wait=30&full=1", params
            )
            assert status == 200 and job["status"] == "succeeded", job
            assert Path(job["params"]["outdir"]) == folder_b / "WGSEv6"
            assert list((folder_b / "WGSEv6").glob("*.tsv"))
