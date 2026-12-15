"""A Library link must not change where a lab file's outputs are saved."""

import sys
from pathlib import Path
from uuid import uuid4

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_build_vcf
from tests.server_helpers import _serve
from wgsextract_cli.api.vcf import VcfExportParams, export
from wgsextract_cli.core import users_workspace
from wgsextract_cli.core.config import output_directory, scoped_config, settings
from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry
from wgsextract_cli.main import main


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
    layer, choice, tmp_path, monkeypatch, capsys
):
    if choice == "read-only" and sys.platform == "win32":
        pytest.skip("Windows chmod does not revoke directory writes")
    lab = tmp_path / "lab"
    lab.mkdir()
    vcf = write_build_vcf(lab / "sample.vcf")
    original = vcf.read_bytes()
    requested = tmp_path / "explicit"
    workspace = tmp_path / "workspace"
    library = workspace / "MyGenomes"
    entry = library / "sample"
    entry.mkdir(parents=True)
    Entry("sample", entry, "Sample", files=[CatalogFile(vcf, "vcf", "lab")]).save()
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    config = tmp_path / "config.toml"
    configured = tmp_path / "settings"
    config.write_text(
        f'mygenomes_library = "{library.as_posix()}"\n'
        + (
            f'output_directory = "{configured.as_posix()}"\n'
            if choice in {"settings", "per-run"}
            else ""
        ),
        encoding="utf-8",
    )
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
        try:
            if choice == "read-only":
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
                with _serve(
                    tmp_path,
                    [lab, configured, requested],
                    mygenomes_root=library,
                    in_process=choice == "read-only",
                ) as client:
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
                        status, saved = client.request(
                            "GET", f"/jobs/{job['id']}?full=1"
                        )
                        assert status == 200 and saved["status"] == "succeeded", saved
                        assert Path(saved["params"]["outdir"]) == expected
            assert vcf.read_bytes() == original
            assert not (workspace / "output").exists()
            if choice == "read-only":
                assert not (lab / "WGSEv6").exists()
            else:
                assert expected is not None and list(expected.glob("*.tsv"))
        finally:
            lab.chmod(0o755)


def test_catalogued_output_refuses_until_the_lab_folder_is_allowed(
    tmp_path, monkeypatch
):
    lab = tmp_path / "lab"
    lab.mkdir()
    source = write_build_vcf(lab / "sample.vcf")
    workspace = tmp_path / "workspace"
    library = workspace / "MyGenomes"
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    entry = library / "sample"
    entry.mkdir(parents=True)
    Entry("sample", entry, "Sample", files=[CatalogFile(source, "vcf", "lab")]).save()
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    config = tmp_path / "config.toml"
    config.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    params = {"vcf_input": str(source)}
    with scoped_config(config):
        with _serve(tmp_path, [library, chosen], mygenomes_root=library) as client:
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

        with _serve(tmp_path, [library, lab], mygenomes_root=library) as client:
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
if request["op"] == "qc/fake-data":
    control.readline()
else:
    sys.exit(_run(request, control, out))
""",
    ]
    destination = lab / "WGSEv6"
    with _serve(tmp_path, [lab], worker_command=worker) as client:
        _, holder = client.request(
            "POST",
            "/ops/qc/fake-data",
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


def test_comprehensive_estimate_accepts_a_primary_lab_vcf_without_outdir(tmp_path):
    source = write_build_vcf(tmp_path / "sample.vcf")
    with _serve(tmp_path, [tmp_path], in_process=True) as client:
        status, check = client.request(
            "POST",
            "/estimate",
            {"op": "analyze/comprehensive", "params": {"vcf_inputs": [str(source)]}},
        )
    assert status == 200 and Path(check["params"]["outdir"]) == tmp_path / "WGSEv6", (
        check
    )


@needs_htslib
def test_guided_fastq_export_refuses_symlinked_bare_output_file(tmp_path):
    lab = tmp_path / "lab"
    lab.mkdir()
    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:200",
                "read1\t0\tchr1\t11\t60\t5M\t*\t0\t0\tAAAAA\tIIIII",
            ],
            lab / "sample.bam",
        )
    )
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
        "input": str(bam),
        "se": "unpaired.fastq.gz",
        "network": "off",
        "threads": 1,
    }
    with scoped_config(config), _serve(tmp_path, [lab], in_process=True) as client:
        status, refused = client.request(
            "POST", "/ops/bam/unalign", admit_params, headers=admit_headers
        )
        assert status == 403 and refused["error"]["code"] == "path_not_allowed", refused
        assert not outside_target.exists()

        paired_id = str(uuid4())
        paired_run = lab / "WGSEv6" / f"convert-{paired_id}"
        paired_run.mkdir(parents=True)
        (paired_run / "custom_r1.fastq.gz").symlink_to(outside_target)
        status, refused = client.request(
            "POST",
            "/ops/bam/unalign",
            {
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
if request["op"] == "qc/fake-data":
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
            "POST", "/ops/qc/fake-data", {"outdir": str(lab / "hold")}
        )
        status, job = client.request(
            "POST", "/ops/bam/unalign", admit_params, headers=queued_headers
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
        ("consensus/dfasta", {}, "dfasta"),
    ],
)
@pytest.mark.parametrize("choice", ["default", "settings"])
def test_guided_yfull_and_dfasta_isolate_per_run_directories(
    tmp_path, op, extra_params, prefix, choice
):
    lab = tmp_path / "lab"
    lab.mkdir()
    source = lab / "sample.bam"
    source.write_bytes(b"")
    configured = tmp_path / "settings"
    configured.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        f'output_directory = "{configured.as_posix()}"\n'
        if choice == "settings"
        else "",
        encoding="utf-8",
    )
    expected_root = configured if choice == "settings" else lab / "WGSEv6"
    first_id, second_id = str(uuid4()), str(uuid4())
    with (
        scoped_config(config),
        _serve(tmp_path, [lab, configured], in_process=True) as client,
    ):
        outdirs = []
        for job_id in (first_id, second_id):
            status, check = client.request(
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
    tmp_path, monkeypatch
):
    folder_a = tmp_path / "folder_a"
    folder_b = tmp_path / "folder_b"
    folder_a.mkdir()
    folder_b.mkdir()
    bam_a = folder_a / "sample.bam"
    bam_a.write_bytes(b"")
    vcf_b = write_build_vcf(folder_b / "sample.vcf")
    workspace = tmp_path / "workspace"
    library = workspace / "MyGenomes"
    entry = library / "sample"
    entry.mkdir(parents=True)
    Entry("sample", entry, "Sample", files=[CatalogFile(vcf_b, "vcf", "lab")]).save()
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    config = tmp_path / "config.toml"
    config.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    params = {"input": str(bam_a), "vcf_input": str(vcf_b)}

    with scoped_config(config):
        with _serve(
            tmp_path, [library, folder_a], mygenomes_root=library, in_process=True
        ) as client:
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

        with _serve(
            tmp_path, [library, folder_a, folder_b], mygenomes_root=library
        ) as client:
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
