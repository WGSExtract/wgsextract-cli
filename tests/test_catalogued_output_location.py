"""A Library link must not change where a lab file's outputs are saved."""

import os
import sys
from pathlib import Path

import pytest

from tests.htslib_helpers import run_wgsextract, write_build_vcf
from tests.server_helpers import _serve
from wgsextract_cli.api.vcf import VcfExportParams, export
from wgsextract_cli.core import users_workspace
from wgsextract_cli.core.config import output_directory, scoped_config, settings
from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry
from wgsextract_cli.core.output_location import fallback_output_directory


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
    layer, choice, tmp_path, monkeypatch, caplog
):
    lab = tmp_path / "lab"
    lab.mkdir()
    vcf = write_build_vcf(lab / "sample.vcf")
    original = vcf.read_bytes()
    requested = tmp_path / "explicit"
    workspace = tmp_path / "workspace"
    fallback = fallback_output_directory(vcf, workspace / "output")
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
        "read-only": fallback,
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
                assert export(VcfExportParams(**params)).status == "ok"
            else:
                with _serve(
                    tmp_path, [lab, configured, requested], mygenomes_root=library
                ) as client:
                    status, check = client.request(
                        "POST", "/estimate", {"op": "vcf/export", "params": params}
                    )
                    assert status == 200 and check["ready"], check
                    assert Path(check["params"]["outdir"]) == expected
                    assert any(
                        issue["code"] == "output_fallback"
                        for issue in check["diagnostics"]
                    ) == (choice == "read-only")
                    status, job = client.request("POST", "/ops/vcf/export", params)
                    assert status == 202, job
                    client.events(job["id"])
                    status, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
                    assert status == 200 and saved["status"] == "succeeded", saved
                    assert Path(saved["params"]["outdir"]) == expected
                    if choice == "read-only":
                        assert saved["output_fallback"] == {
                            "reason": "not_writable",
                            "lab_folder": str(lab),
                            "destination": str(fallback),
                        }
            assert list(expected.glob("*.tsv"))
            assert vcf.read_bytes() == original
            if choice == "read-only":
                assert not (lab / "WGSEv6").exists()
                if layer != "server":
                    assert (
                        str(fallback) in caplog.text and "isn't writable" in caplog.text
                    )
        finally:
            lab.chmod(0o755)


def test_catalogued_output_falls_back_until_the_lab_folder_is_allowed(
    tmp_path, monkeypatch
):
    lab = tmp_path / "lab"
    lab.mkdir()
    source = write_build_vcf(lab / "sample.vcf")
    workspace = tmp_path / "workspace"
    library = workspace / "MyGenomes"
    fallback = fallback_output_directory(source, workspace / "output")
    entry = library / "sample"
    entry.mkdir(parents=True)
    Entry("sample", entry, "Sample", files=[CatalogFile(source, "vcf", "lab")]).save()
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    config = tmp_path / "config.toml"
    config.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    params = {"vcf_input": str(source)}
    with scoped_config(config):
        with _serve(tmp_path, [library], mygenomes_root=library) as client:
            status, job = client.request("POST", "/ops/vcf/export", params)
            assert status == 202, job
            client.events(job["id"])
            _, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
            assert saved["status"] == "succeeded", saved
            assert saved["output_fallback"] == {
                "reason": "not_allowed",
                "lab_folder": str(lab),
                "destination": str(fallback),
            }
            status, explicit = client.request(
                "POST", "/ops/vcf/export", {**params, "outdir": str(lab / "WGSEv6")}
            )
            assert status == 403 and explicit["error"]["code"] == "path_not_allowed"
            assert not (lab / "WGSEv6").exists()
            status, rerun = client.request("POST", f"/jobs/{job['id']}/rerun")
            assert status == 202, rerun
            client.events(rerun["id"])
            _, repeated = client.request("GET", f"/jobs/{rerun['id']}?full=1")
            repeated_folder = Path(repeated["params"]["outdir"])
            assert repeated["status"] == "succeeded", repeated
            assert repeated_folder.parent == fallback
            assert repeated["output_fallback"]["destination"] == str(repeated_folder)
            forbidden, _ = client.request(
                "POST", "/ops/vcf/export", {**params, "outdir": str(fallback)}
            )
            assert forbidden == 403
        with _serve(tmp_path, [library, lab], mygenomes_root=library) as client:
            status, job = client.request("POST", "/ops/vcf/export", params)
            assert status == 202, job
            client.events(job["id"])
            _, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
            assert saved["status"] == "succeeded", saved
            assert "output_fallback" not in saved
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
    destination = lab / "results"
    with _serve(tmp_path, [lab], worker_command=worker) as client:
        _, holder = client.request(
            "POST", "/ops/qc/fake-data", {"outdir": str(lab / "hold")}
        )
        status, job = client.request(
            "POST",
            "/ops/vcf/export",
            {"vcf_input": str(vcf), "outdir": str(destination)},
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
    with _serve(tmp_path, [tmp_path]) as client:
        status, check = client.request(
            "POST",
            "/estimate",
            {"op": "analyze/comprehensive", "params": {"vcf_inputs": [str(source)]}},
        )
    assert status == 200 and Path(check["params"]["outdir"]) == tmp_path / "WGSEv6", (
        check
    )


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX directory modes")
def test_fallback_keeps_same_named_lab_inputs_and_their_results_separate(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    labs = [tmp_path / "lab-a", tmp_path / "lab-b"]
    for lab in labs:
        lab.mkdir()
    first = write_build_vcf(labs[0] / "sample.vcf")
    second = write_build_vcf(labs[1] / "sample.vcf")
    second.write_text(
        second.read_text(encoding="utf-8").replace("\t2\t", "\t3\t"), encoding="utf-8"
    )
    try:
        for lab in labs:
            lab.chmod(0o555)
        with _serve(tmp_path, labs) as client:

            def run(source):
                status, job = client.request(
                    "POST", "/ops/vcf/export?wait=30&full=1", {"vcf_input": str(source)}
                )
                assert status == 200 and job["status"] == "succeeded", job
                return next(
                    Path(output["path"])
                    for output in job["result"]["outputs"]
                    if output["path"].endswith(".tsv")
                )

            original = run(first)
            before = original.read_bytes()
            other = run(second)
        assert original.parent != other.parent
        assert original.read_bytes() == before
        assert other.read_bytes() != before
    finally:
        for lab in labs:
            lab.chmod(0o755)
