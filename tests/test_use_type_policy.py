"""Issue 2615 Phase 2a: use_type config setting, central policy enforcement, and download/execution gates."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from wgsextract_cli.api._ref_acmg import RefAcmgDataParams
from wgsextract_cli.api._specs.health import (
    HealthAcmgParams,
    HealthCyp2d6Params,
    HealthPgsParams,
)
from wgsextract_cli.api._specs.lineage import LineageMtParams
from wgsextract_cli.api._specs.reads import ReadsBasecallParams
from wgsextract_cli.api.vcf_specs.annotations import (
    AnnotateCaddParams,
    AnnotateChainParams,
    AnnotatePharmgkbParams,
    AnnotateRevelParams,
    AnnotateSpliceaiParams,
)
from wgsextract_cli.commands import basecall, lineage
from wgsextract_cli.commands.annotate import (
    chain,
    clinvar_revel,
    deleteriousness,
    splicing,
)
from wgsextract_cli.commands.health import acmg, cyp2d6
from wgsextract_cli.commands.health import pgs as health_pgs
from wgsextract_cli.commands.ref import acmg_data as ref_acmg_data
from wgsextract_cli.core import (
    _acmg_data_build,
    _acmg_data_plan,
    acmg_sites,
    annotation_resources,
    config,
    haplogrep_trees,
    managed_binaries,
    optional_tools,
    pgs,
    pharmgkb,
)
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.main import main
from wgsextract_cli.policy import (
    allowed_use_for,
    configured_use_type,
    is_use_allowed,
    normalize_use_type,
    require_allowed_haplogrep_tree,
    require_allowed_pgs_score,
    require_allowed_tool,
    require_allowed_use,
    resource_license,
    tool_licenses_policy,
    use_types_policy,
)
from wgsextract_cli.server import plan_helper
from wgsextract_cli.server.request_errors import RequestError

RESTRICTED_RESOURCES = (
    "cadd",
    "revel",
    "spliceai",
    "pharmgkb",
    "mitotree_rcrs",
    "ucsc_liftover_chains",
)
UNRESTRICTED_RESOURCES = (
    "alphamissense",
    "clinvar",
    "cytobands",
    "dbsnp",
    "gene_map",
    "gnomad",
    "phylop",
    "vep",
    "ybrowse",
    "yleaf_ybrowse_positions",
    "yleaf_yfull_tree",
)


def _write_config(tmp_path: Path, body: str) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def test_use_type_config_defaults_persistence_and_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _write_config(tmp_path, "")
    with config.scoped_config(cfg):
        assert configured_use_type() == "personal"
        assert config.typed_settings().use_type == "personal"

        # wgsextract config prints use_type as [DEFAULT/UNSET] when omitted.
        main(["--config", str(cfg), "config"])
        out = capsys.readouterr().out
        lines = {line.split()[0]: line for line in out.splitlines() if line.strip()}
        assert "personal" in lines["use_type"]
        assert "[DEFAULT/UNSET]" in lines["use_type"]

        # Valid values persist and reload cleanly (including case-insensitive load).
        for value in ("academic", "commercial", "personal"):
            config.save_config({"use_type": value})
            assert configured_use_type() == value
            assert config.typed_settings().use_type == value

        config.save_config({"use_type": "commercial"})
        main(["--config", str(cfg), "config"])
        out = capsys.readouterr().out
        lines = {line.split()[0]: line for line in out.splitlines() if line.strip()}
        assert "commercial" in lines["use_type"]
        assert "[SET]" in lines["use_type"]

        # Case-folded values in config.toml are normalized cleanly.
        cfg.write_text('use_type = "Commercial"\n', encoding="utf-8")
        config.reload_settings()
        assert configured_use_type() == "commercial"

        # Invalid use_type values are rejected on save and on load.
        with pytest.raises(WGSExtractError, match="use_type"):
            config.save_config({"use_type": "enterprise"})
        with pytest.raises(WGSExtractError, match="use_type"):
            config.save_config({"use_type": 42})

    bad_cfg = _write_config(tmp_path, 'use_type = "invalid_mode"\n')
    with pytest.raises(WGSExtractError, match="use_type"):
        with config.scoped_config(bad_cfg):
            pass


def test_central_policy_use_type_rules_and_aliases() -> None:
    ut = use_types_policy()
    assert ut.default_use_type == "personal"
    assert ut.ordered_use_types == ("personal", "academic", "commercial")
    assert normalize_use_type("  ACADEMIC ") == "academic"
    with pytest.raises(ValueError, match="Invalid use_type"):
        normalize_use_type("for-profit")

    # Restricted resources allow personal + academic, block commercial with summary & URL.
    for res_id in RESTRICTED_RESOURCES:
        entry = resource_license(res_id)
        assert allowed_use_for(res_id) == ("personal", "academic")
        assert is_use_allowed(res_id, use_type="personal") is True
        assert is_use_allowed(res_id, use_type="academic") is True
        assert is_use_allowed(res_id, use_type="commercial") is False
        require_allowed_use(res_id, use_type="personal")
        require_allowed_use(res_id, use_type="academic")
        with pytest.raises(UsageError) as exc_info:
            require_allowed_use(res_id, use_type="commercial")
        msg = str(exc_info.value)
        assert entry.summary in msg
        assert entry.license_url in msg

    # Aliases resolve cleanly.
    assert is_use_allowed("mitotree-rcrs", use_type="commercial") is False
    assert is_use_allowed("haplogrep:mitotree-rcrs", use_type="commercial") is False
    assert is_use_allowed("ucsc-liftover-chains", use_type="commercial") is False
    assert is_use_allowed("web:gene-iobio", use_type="commercial") is False
    assert is_use_allowed("tool:dorado", use_type="commercial") is False
    assert is_use_allowed("tool:cyrius", use_type="commercial") is False
    assert is_use_allowed("tool:paraphase", use_type="commercial") is True

    # Tool licences include summary & terms URL in refusal.
    tools = tool_licenses_policy()
    for tool_id, expected_url in (
        ("cyrius", tools.cyrius.license_url),
        ("dorado", tools.dorado.url),
        ("gene_iobio", tools.gene_iobio.license_url),
    ):
        with pytest.raises(UsageError) as exc_info:
            require_allowed_use(tool_id, use_type="commercial")
        assert expected_url in str(exc_info.value)

    # Exact licence encoding: PGS000027 is academic-only (excludes personal AND commercial).
    assert allowed_use_for("PGS000027") == ("academic",)
    assert is_use_allowed("pgs-score:PGS000027", use_type="academic") is True
    assert is_use_allowed("PGS000027", use_type="personal") is False
    assert is_use_allowed("PGS000027", use_type="commercial") is False
    require_allowed_pgs_score("PGS000027", use_type="academic")
    for blocked in ("personal", "commercial"):
        with pytest.raises(UsageError) as exc_info:
            require_allowed_pgs_score("PGS000027", use_type=blocked)
        assert "https://www.pgscatalog.org/rest/score/PGS000027/" in str(exc_info.value)
    # Unrestricted PGS scores (like curated bmi PGS005198) are never blocked.
    require_allowed_pgs_score("PGS005198", use_type="commercial")

    # Unrestricted resources are always allowed for commercial use.
    for res_id in UNRESTRICTED_RESOURCES:
        assert is_use_allowed(res_id, use_type="commercial") is True
        require_allowed_use(res_id, use_type="commercial")

    # Unknown resource fails closed on require_allowed_use.
    with pytest.raises(KeyError, match="Unknown resource or feature license"):
        require_allowed_use("nonexistent-resource", use_type="commercial")


def test_commercial_use_refuses_restricted_downloads_and_installs(
    tmp_path: Path,
) -> None:
    cfg = _write_config(tmp_path, 'use_type = "commercial"\n')
    reflib = str(tmp_path / "reflib")

    with config.scoped_config(cfg):
        download_calls: tuple[tuple[Callable[[], object], str], ...] = (
            (lambda: annotation_resources.download_cadd(reflib, "hg38"), "cadd"),
            (lambda: annotation_resources.download_revel(reflib), "revel"),
            (lambda: annotation_resources.download_spliceai(reflib), "spliceai"),
            (lambda: pharmgkb.download_pharmgkb(reflib), "pharmgkb"),
        )
        for fn, res_id in download_calls:
            entry = resource_license(res_id)
            with pytest.raises(UsageError) as exc_info:
                fn()
            msg = str(exc_info.value)
            assert entry.summary in msg
            assert entry.license_url in msg

        # Haplogrep mitotree-rcrs refused even if already verified on disk.
        tree = haplogrep_trees.tree_location("mitotree-rcrs", reflib)
        tree.path.parent.mkdir(parents=True, exist_ok=True)
        tree.path.write_text("tree: fake\n", encoding="utf-8")
        with pytest.raises(UsageError) as exc_info:
            haplogrep_trees.ensure_tree("mitotree-rcrs", reflib)
        mito = resource_license("mitotree_rcrs")
        assert mito.summary in str(exc_info.value)
        assert mito.license_url in str(exc_info.value)
        # Non-restricted default tree is NOT blocked by use_type.
        require_allowed_haplogrep_tree("phylotree-fu-rcrs")

        # Dorado managed binary install refused even with accept_license=True.
        dorado_spec = next(iter(managed_binaries.MANAGED_BINARIES["dorado"].values()))
        with pytest.raises(UsageError) as exc_info:
            managed_binaries.install("dorado", dorado_spec, accept_license=True)
        assert tool_licenses_policy().dorado.url in str(exc_info.value)

        # Cyrius optional tool install refused for commercial use.
        with pytest.raises(UsageError) as exc_info:
            optional_tools.install("cyrius")
        assert tool_licenses_policy().cyrius.license_url in str(exc_info.value)

        # Unrestricted tools are not blocked by require_allowed_tool.
        require_allowed_tool("plink2")
        require_allowed_tool("rgatk")
        require_allowed_tool("paraphase")

        # PGS000027 catalog download refused for commercial use.
        with pytest.raises(UsageError, match="PGS000027"):
            pgs.catalog_file("PGS000027", "GRCh38", tmp_path / "pgs_cache")

        # Server public download preflight refuses restricted resources with HTTP 403.
        with pytest.raises(RequestError) as req_exc:
            plan_helper._handle_prepare_public_download(
                {"body": {"kind": "resource", "id": "cadd", "options": {}}},
                MagicMock(),
                None,
            )
        assert req_exc.value.status == 403
        assert req_exc.value.code == "use_type_disallowed"
        assert resource_license("cadd").license_url in str(req_exc.value)


def test_commercial_use_refuses_already_installed_restricted_features(
    tmp_path: Path,
) -> None:
    cfg = _write_config(tmp_path, 'use_type = "commercial"\n')
    sample_vcf = tmp_path / "sample.vcf.gz"
    sample_vcf.write_bytes(b"fake")
    sample_bam = tmp_path / "sample.bam"
    sample_bam.write_bytes(b"fake")
    pod5 = tmp_path / "reads.pod5"
    pod5.write_bytes(b"fake")

    # Pre-create fake already-installed restricted annotation files on disk.
    installed_cadd = tmp_path / "cadd_hg38.tsv.gz"
    installed_revel = tmp_path / "revel_hg38.tsv.gz"
    installed_spliceai = tmp_path / "spliceai_hg38.vcf.gz"
    installed_pharmgkb = tmp_path / "pharmgkb_hg38.tsv.gz"
    for path in (
        installed_cadd,
        installed_revel,
        installed_spliceai,
        installed_pharmgkb,
    ):
        path.write_bytes(b"installed")

    with config.scoped_config(cfg):
        with pytest.raises(UsageError) as exc_info:
            deleteriousness.run_cadd(
                AnnotateCaddParams(input=sample_vcf, cadd_file=installed_cadd)
            )
        assert resource_license("cadd").license_url in str(exc_info.value)

        with pytest.raises(UsageError) as exc_info:
            clinvar_revel.run_revel(
                AnnotateRevelParams(input=sample_vcf, revel_file=installed_revel)
            )
        assert resource_license("revel").license_url in str(exc_info.value)

        with pytest.raises(UsageError) as exc_info:
            splicing.run_spliceai(
                AnnotateSpliceaiParams(
                    input=sample_vcf, spliceai_file=installed_spliceai
                )
            )
        assert resource_license("spliceai").license_url in str(exc_info.value)

        with pytest.raises(UsageError) as exc_info:
            splicing.run_pharmgkb(
                AnnotatePharmgkbParams(
                    input=sample_vcf, pharmgkb_file=installed_pharmgkb
                )
            )
        assert resource_license("pharmgkb").license_url in str(exc_info.value)

        # annotate chain: skip_reason blocks already-installed restricted tracks, and
        # _run_steps refuses them outright when --continue-on-error is not set.
        fake_lib = SimpleNamespace(
            root=str(tmp_path),
            fasta=None,
            cadd_file=str(installed_cadd),
            revel_file=str(installed_revel),
            clinvar_vcf=str(sample_vcf),
        )
        reason = chain.skip_reason("cadd", fake_lib)  # type: ignore[arg-type]
        assert reason is not None
        assert resource_license("cadd").license_url in reason
        with pytest.raises(UsageError) as exc_info:
            chain._run_steps(
                MagicMock(),
                AnnotateChainParams(input=sample_vcf, annotations="cadd"),
                ["cadd"],
                str(sample_vcf),
                tmp_path,
                fake_lib,  # type: ignore[arg-type]
                [],
                [],
                None,
                None,
                SimpleNamespace(best_effort=False),  # type: ignore[arg-type]
            )
        assert resource_license("cadd").license_url in str(exc_info.value)

        # lineage mt with mitotree-rcrs refused for commercial.
        with pytest.raises(UsageError) as exc_info:
            lineage.run_mt_haplogroup(
                LineageMtParams(input=sample_vcf, tree="mitotree-rcrs")
            )
        assert resource_license("mitotree_rcrs").license_url in str(exc_info.value)

        # reads basecall (Dorado) refused for commercial even if Dorado is installed.
        with pytest.raises(UsageError) as exc_info:
            basecall.run_basecall(ReadsBasecallParams(input=pod5))
        assert tool_licenses_policy().dorado.url in str(exc_info.value)

        # health cyp2d6 (Cyrius) refused for commercial even if Cyrius is installed.
        with pytest.raises(UsageError) as exc_info:
            cyp2d6.run_cyp2d6(HealthCyp2d6Params(input=sample_bam))
        assert tool_licenses_policy().cyrius.license_url in str(exc_info.value)

        # health acmg (requires REVEL + SpliceAI) refused for commercial even if built.
        with pytest.raises(UsageError) as exc_info:
            acmg.run_acmg(HealthAcmgParams(input=sample_vcf, research_acmg=True))
        assert resource_license("revel").license_url in str(exc_info.value)

        # ref acmg-data (non-dry-run), _acmg_data_build.build, and acmg_sites.build_for_run refused.
        with pytest.raises(UsageError) as exc_info:
            ref_acmg_data.run_acmg_data(
                RefAcmgDataParams(ref=tmp_path, chromosomes="chr22", download=False)
            )
        assert resource_license("revel").license_url in str(exc_info.value)

        fake_plan = _acmg_data_plan.Plan(
            reflib=tmp_path,
            sa_dir=tmp_path / "sa",
            release="116",
            chromosomes=["chr22"],
            spliceai=None,
            steps=[
                _acmg_data_plan.Step(
                    name="revel_chr22", source="revel", chromosome="chr22"
                )
            ],
        )
        with pytest.raises(UsageError) as exc_info:
            _acmg_data_build.build(fake_plan, 1, None, lambda _p: None)
        assert resource_license("revel").license_url in str(exc_info.value)

        with pytest.raises(UsageError) as exc_info:
            acmg_sites.build_for_run(
                {"spliceai": ["chr22"]},
                str(sample_vcf),
                fake_lib,  # type: ignore[arg-type]
                str(tmp_path / "sa"),
                str(tmp_path),
                1,
                None,
            )
        assert resource_license("spliceai").license_url in str(exc_info.value)

        # health pgs refuses academic-only PGS000027 even from a local --scoring-file.
        local_pgs = tmp_path / "PGS000027.txt"
        local_pgs.write_text(
            "#pgs_id=PGS000027\n"
            "#genome_build=GRCh38\n"
            "chr_name\tchr_position\teffect_allele\teffect_weight\n"
            "1\t100\tA\t0.1\n",
            encoding="utf-8",
        )
        with pytest.raises(UsageError) as exc_info:
            health_pgs._scoring_files(
                HealthPgsParams(
                    input=sample_vcf, build="GRCh38", scoring_file=local_pgs
                ),
                tmp_path,
            )
        assert "https://www.pgscatalog.org/rest/score/PGS000027/" in str(exc_info.value)

    # Academic use permits academic-only PGS000027 local scoring file!
    academic_cfg = _write_config(tmp_path, 'use_type = "academic"\n')
    with config.scoped_config(academic_cfg):
        loaded = health_pgs._scoring_files(
            HealthPgsParams(input=sample_vcf, build="GRCh38", scoring_file=local_pgs),
            tmp_path,
        )
        assert len(loaded) == 1
        assert loaded[0].metadata["pgs_id"] == "PGS000027"
