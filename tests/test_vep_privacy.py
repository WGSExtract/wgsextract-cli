"""Ensembl VEP's local cache boundary (#1238)."""

import shlex
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, vcf_calls
from tests.test_vep_run import _bam_with_snps, _vcf, ensembl_test_cache
from tests.test_vep_run import fake_vep as fake_vep
from wgsextract_cli import api
from wgsextract_cli.api import AnnotateVepParams

pytestmark = [
    needs_htslib,
    pytest.mark.skipif(sys.platform == "win32", reason="Ensembl VEP needs POSIX"),
]


@pytest.mark.parametrize("refseq", [False, True])
def test_1238_ensembl_raw_release_override_still_uses_local_cache(
    tmp_path, fake_vep, refseq
):
    vcf = _vcf(tmp_path / "s.vcf.gz")
    cache = ensembl_test_cache(tmp_path / "cache", version="115")
    if refseq:
        (cache / "homo_sapiens").rename(cache / "homo_sapiens_refseq")
    extra = " --refseq" if refseq else ""

    run_wgsextract(
        "annotate", "vep", "-i", vcf, "--vep-cache", str(cache), "--assembly", "GRCh38",
        f"--vep-args=--cache_version 115{extra}",
    )  # fmt: skip

    [args] = fake_vep()
    # contract: annotation must not send sample-derived queries to Ensembl.
    assert "--offline" in args and "--database" not in args
    assert vcf_calls(tmp_path / "WGSEv6" / "s_vep.vcf.gz") == [
        ("1", "10", "A", "G", "0/1")
    ]


def test_1238_missing_ensembl_cache_stops_before_bam_variant_calling(
    tmp_path, fake_vep, monkeypatch, caplog
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    fasta, bam = _bam_with_snps(tmp_path)
    params = AnnotateVepParams(
        input=Path(bam), ref=Path(fasta), engine="ensembl", vep_assembly="GRCh38",
        vep_cache=tmp_path / "missing",
    )  # fmt: skip

    with caplog.at_level("INFO"), pytest.raises(api.CommandFailed) as caught:
        api.annotate.vep(params)
    error = caught.value.result.error
    assert error is not None and error.code == "vep_cache_missing"
    assert "Performing variant calling" not in caplog.text
    assert not fake_vep()


def test_1931_ensembl_does_not_inherit_remote_annotation_configuration(
    tmp_path: Path,
    fake_vep: Callable[[], list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vcf = _vcf(tmp_path / "s.vcf.gz")
    cache = ensembl_test_cache(tmp_path / ".vep")
    (cache / "vep.ini").write_text(
        "custom https://example.invalid/annotation.vcf.gz\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VEP_CUSTOM", "https://example.invalid/network-sentinel")

    run_wgsextract(
        "annotate", "vep", "-i", vcf, "--vep-cache", str(cache), "--assembly", "GRCh38",
    )  # fmt: skip

    [args] = fake_vep()
    # contract: invoking Ensembl must not send sample-derived queries.
    assert "--offline" in args
    assert vcf_calls(tmp_path / "WGSEv6" / "s_vep.vcf.gz") == [
        ("1", "10", "A", "G", "0/1")
    ]


@pytest.mark.parametrize("use_explicit_dir", [True, False])
def test_1931_ensembl_keeps_local_plugin_options_without_inheriting_home_config(
    tmp_path: Path,
    fake_vep: Callable[[], list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
    use_explicit_dir: bool,
) -> None:
    vcf = _vcf(tmp_path / "s.vcf.gz")
    cache = ensembl_test_cache(tmp_path / ".vep")
    (cache / "vep.ini").write_text(
        "custom https://example.invalid/annotation.vcf.gz\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    config_dir = tmp_path / "local-config"
    config_dir.mkdir()
    ini = config_dir / "custom.ini"
    ini.write_text(f'dir "{config_dir}"\n', encoding="utf-8")
    local_config = (
        f"--dir {shlex.quote(str(config_dir))}" if use_explicit_dir
        else f"--config {shlex.quote(str(ini))}"
    )  # fmt: skip
    run_wgsextract(
        "annotate", "vep", "-i", vcf, "--vep-cache", str(cache), "--assembly", "GRCh38",
        f"--vep-args={local_config} --plugin LocalPlugin",
    )  # fmt: skip

    [args] = fake_vep()
    # contract: leave explicit config's dir and its implied Plugins path intact.
    if use_explicit_dir:
        assert Path(args[args.index("--dir") + 1]) == config_dir
    else:
        assert "--dir" not in args and Path(args[args.index("--config") + 1]) == ini
    assert "--dir_plugins" not in args and "--offline" in args


def test_1931_default_ensembl_plugins_survive_spaces_in_scratch(
    tmp_path: Path,
    fake_vep: Callable[[], list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vcf = _vcf(tmp_path / "s.vcf.gz")
    cache = ensembl_test_cache(tmp_path / ".vep")
    plugins = cache / "Plugins"
    plugins.mkdir()
    (plugins / "WGSESpaceProbe.pm").touch()
    monkeypatch.setenv("HOME", str(tmp_path))

    run_wgsextract(
        "annotate", "vep", "-i", vcf, "--vep-cache", str(cache), "--assembly", "GRCh38",
        "--outdir", str(tmp_path / "results with spaces"),
        "--vep-args=--plugin WGSESpaceProbe",
    )  # fmt: skip

    assert vcf_calls(tmp_path / "results with spaces" / "s_vep.vcf.gz") == [
        ("1", "10", "A", "G", "0/1")
    ]


@pytest.mark.parametrize(
    ("separator", "directories"),
    [(" ", ("Plugins",)), ("=", ("Plugins",)), ("=", ("Plugins", "MorePlugins"))],
)
def test_1931_explicit_ensembl_plugins_use_the_original_home(
    tmp_path: Path,
    fake_vep: Callable[[], list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
    separator: str,
    directories: tuple[str, ...],
) -> None:
    home = tmp_path / "home with spaces"
    monkeypatch.setenv("HOME", str(home))
    cache = ensembl_test_cache(tmp_path / "cache")
    vcf = _vcf(tmp_path / "s.vcf.gz")
    directory_arg = shlex.quote(" ".join(f"~/.vep/{name}" for name in directories))
    run_wgsextract(
        "annotate", "vep", "-i", vcf, "--vep-cache", str(cache), "--assembly", "GRCh38",
        f"--vep-args=--dir_plugins{separator}{directory_arg} --plugin ExplicitPlugin",
    )  # fmt: skip

    [args] = fake_vep()
    # contract: explicit plugin paths resolve relative to the real home, not scratch.
    i = next(i for i, arg in enumerate(args) if arg.startswith("--dir_plugins"))
    value = args[i + 1] if separator == " " else args[i].partition("=")[2]
    assert shlex.split(value) == [str(home / ".vep" / name) for name in directories]


def test_1238_unknown_assembly_guidance_does_not_default_to_grch38(
    tmp_path, fake_vep, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    vcf = Path(_vcf(tmp_path / "s.vcf.gz"))
    index = Path(f"{vcf}.tbi")
    index.unlink()
    with pytest.raises(api.CommandFailed) as caught:
        api.annotate.vep(
            AnnotateVepParams(
                input=vcf, engine="ensembl", vep_cache=tmp_path / "missing"
            )
        )
    error = caught.value.result.error
    assert error is not None and error.code == "vep_cache_missing"
    assert "Could not infer the assembly" in error.message
    assert "use the same --assembly for download and annotation" in error.message
    assert "--assembly ASSEMBLY" in error.message
    assert not index.exists()
    assert not fake_vep()
