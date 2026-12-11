"""A Library link must not change where a lab file's outputs are saved."""

from pathlib import Path

import pytest

from tests.htslib_helpers import run_wgsextract, write_build_vcf
from tests.server_helpers import _serve
from wgsextract_cli.api.vcf import VcfExportParams, export
from wgsextract_cli.core import users_workspace
from wgsextract_cli.core.config import output_directory, scoped_config, settings
from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry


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
    fallback = workspace / "output"
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    config = tmp_path / "config.toml"
    configured = tmp_path / "settings"
    if choice in {"settings", "per-run"}:
        config.write_text(
            f'output_directory = "{configured.as_posix()}"\n', encoding="utf-8"
        )
    else:
        config.write_text("", encoding="utf-8")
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
                with _serve(tmp_path, [lab, configured, requested, fallback]) as client:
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
    library, fallback = workspace / "MyGenomes", workspace / "output"
    entry = library / "sample"
    entry.mkdir(parents=True)
    Entry("sample", entry, "Sample", files=[CatalogFile(source, "vcf", "lab")]).save()
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    config = tmp_path / "config.toml"
    config.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    params = {"vcf_input": str(source)}
    with scoped_config(config):
        with _serve(tmp_path, [library, fallback], mygenomes_root=library) as client:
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
            assert Path(repeated["params"]["outdir"]) == fallback
        with _serve(
            tmp_path, [library, fallback, lab], mygenomes_root=library
        ) as client:
            status, job = client.request("POST", "/ops/vcf/export", params)
            assert status == 202, job
            client.events(job["id"])
            _, saved = client.request("GET", f"/jobs/{job['id']}?full=1")
            assert saved["status"] == "succeeded", saved
            assert "output_fallback" not in saved
            assert Path(saved["params"]["outdir"]) == lab / "WGSEv6"
