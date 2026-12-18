"""Issue 2615 Phase 2a: use_type config setting, central policy enforcement, and download/execution gates."""

from __future__ import annotations

import gzip
import io
import json
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock
from urllib.parse import urlparse
from urllib.response import addinfourl

import pytest

from scripts import ont_hg002_data
from wgsextract_cli.api._ref_acmg import RefAcmgDataParams
from wgsextract_cli.api._specs.health import (
    HealthAcmgParams,
    HealthCyp2d6Params,
    HealthPgsParams,
)
from wgsextract_cli.api._specs.lineage import LineageMtParams
from wgsextract_cli.api._specs.reads import ReadsBasecallParams
from wgsextract_cli.api._specs.ref import RefHaplogrepParams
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
from wgsextract_cli.commands.ref import library_commands
from wgsextract_cli.commands.vcf import clair3_models
from wgsextract_cli.core import (
    _acmg_data_build,
    _acmg_data_plan,
    acmg_data,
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
    pgs_license_text_allowed_use,
    require_allowed_haplogrep_tree,
    require_allowed_pgs_license_text,
    require_allowed_pgs_score,
    require_allowed_tool,
    require_allowed_use,
    resource_license,
    tool_licenses_policy,
    use_policy_decision,
    use_restriction,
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
    "gerp_hg38",
    "gnomad_v4",
    "phylop",
    "vep",
    "ybrowse",
    "yleaf_theytree",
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
        ctx = plan_helper.PreflightContext(
            allowed=[str(tmp_path)],
            default_outdir=str(tmp_path),
            config_path=str(cfg),
        )
        with pytest.raises(RequestError) as req_exc:
            plan_helper._handle_prepare_public_download(
                {"body": {"kind": "resource", "id": "cadd", "options": {}}},
                ctx,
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


def _load_resource_licence_register() -> dict[str, tuple[frozenset[str] | None, str]]:
    """Parse (allowed_use | None, commercial_licence_required) directly from
    docs/standards/resource-licences.md."""
    doc = Path(__file__).resolve().parents[1] / "docs/standards/resource-licences.md"
    lines = doc.read_text(encoding="utf-8").splitlines()
    start = next(
        i + 1
        for i, line in enumerate(lines)
        if line.strip() == "## Resource licence register"
    )
    rows: list[str] = []
    for line in lines[start:]:
        stripped = line.strip()
        if not stripped:
            if rows:
                break
            continue
        if stripped.startswith("|"):
            rows.append(stripped)
        elif rows:
            break
    parsed: dict[str, tuple[frozenset[str] | None, str]] = {}
    for raw in rows[2:]:
        cells = [cell.strip().strip("`") for cell in raw.strip()[1:-1].split("|")]
        allowed_raw = cells[4]
        allowed = (
            None
            if allowed_raw == "unverified"
            else frozenset(
                part.strip() for part in allowed_raw.split(",") if part.strip()
            )
        )
        parsed[cells[0]] = (allowed, cells[5])
    return parsed


def test_policy_unverified_entries_match_resource_licences_register() -> None:
    """P0: central policy distinguishes unverified from verified grants and matches
    docs/standards/resource-licences.md directly without a second hand-written list."""
    register = _load_resource_licence_register()

    register_to_policy = {
        "clinvar": "clinvar",
        "cadd": "cadd",
        "revel": "revel",
        "spliceai": "spliceai",
        "alphamissense": "alphamissense",
        "gnomad-v4.1": "gnomad_v4",
        "gnomad-v2.1.1": "gnomad_v2",
        "dbsnp": "dbsnp",
        "gene-map": "gene_map",
        "cytobands": "cytobands",
        "phylop": "phylop",
        "gerp-hg38": "gerp_hg38",
        "gerp-hg19": "gerp_hg19",
        "vep-cache": "vep",
        "pharmgkb": "pharmgkb",
        "pgs-score:PGS000027": "PGS000027",
        "yleaf:theytree": "yleaf_theytree",
        "yleaf:yfull-tree": "yleaf_yfull_tree",
        "yleaf:yfull-positions": "yleaf_ybrowse_positions",
        "ybrowse": "ybrowse",
        "haplogrep:mitotree-rcrs": "mitotree_rcrs",
        "bootstrap": "bootstrap",
        "microarray-targets": "microarray",
        "ancestry-ref": "ancestry",
        "clair3-models-rerio": "clair3_models_rerio",
        "tool:dorado": "dorado",
        "tool:cyrius": "cyrius",
        "tool:paraphase": "paraphase",
        "web:gene-iobio": "gene_iobio",
        "benchmark-ont-hg002": "benchmark_ont_hg002",
    }

    expected_comm_map = {
        "no": "allowed",
        "yes": "restricted",
        "unverified": "unverified",
    }
    for reg_id, policy_id in register_to_policy.items():
        reg_allowed_use, reg_commercial_required = register[reg_id]
        restriction = use_restriction(policy_id)
        assert restriction is not None, f"{policy_id} missing from central policy"
        assert (
            restriction.commercial_status == expected_comm_map[reg_commercial_required]
        ), f"{reg_id} -> {policy_id} commercial_status mismatch"
        if reg_allowed_use is None:
            assert restriction.use_status == "unverified", reg_id
            assert allowed_use_for(policy_id) is None, reg_id
            # is_use_allowed NEVER returns a false-affirmative True for unverified terms.
            for ut in ("personal", "academic", "commercial"):
                assert is_use_allowed(policy_id, use_type=ut) is False, (reg_id, ut)
            if reg_commercial_required == "yes":
                assert (
                    use_policy_decision(policy_id, use_type="commercial")
                    == "disallowed"
                )
                assert (
                    use_policy_decision(policy_id, use_type="personal") == "unverified"
                )
            else:
                # Unverified without a verified commercial restriction is never blanket-blocked.
                for ut in ("personal", "academic", "commercial"):
                    assert use_policy_decision(policy_id, use_type=ut) == "unverified"
                    require_allowed_use(policy_id, use_type=ut)
        else:
            assert restriction.use_status == "verified", reg_id
            assert set(restriction.allowed_use) == reg_allowed_use, reg_id
            for ut in ("personal", "academic", "commercial"):
                expected_allowed = ut in reg_allowed_use
                assert is_use_allowed(policy_id, use_type=ut) is expected_allowed

    # Build/release-specific verified entries stay allowed while aggregate/unverified variants stay unverified.
    assert is_use_allowed("gerp", use_type="commercial") is False
    assert use_policy_decision("gerp", use_type="commercial") == "unverified"
    assert is_use_allowed("gerp-hg38", use_type="commercial") is True
    assert is_use_allowed("gerp-hg19", use_type="commercial") is False
    assert use_policy_decision("gerp-hg19", use_type="commercial") == "unverified"
    assert is_use_allowed("gnomad", use_type="commercial") is False
    assert use_policy_decision("gnomad", use_type="commercial") == "unverified"
    assert is_use_allowed("gnomad-v4.1", use_type="commercial") is True
    assert is_use_allowed("gnomad-v2.1.1", use_type="commercial") is False
    assert use_policy_decision("gnomad-v2.1.1", use_type="commercial") == "unverified"


def test_ont_hg002_reads_blocked_for_commercial_but_giab_truth_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, 'use_type = "commercial"\n')
    downloads: list[str] = []

    def fake_download(url: str, dest: str, **_kwargs: object) -> bool:
        downloads.append(url)
        Path(dest).write_bytes(b"truth")
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.downloads.download_file", fake_download
    )
    with config.scoped_config(cfg):
        # Selecting an ONT HG002 read asset fails before any download.
        with pytest.raises(UsageError) as exc_info:
            ont_hg002_data.fetch(
                tmp_path / "out", ["hg002_ont_r1041_chr20_10-15Mb.cram"]
            )
        assert resource_license("benchmark_ont_hg002").license_url in str(
            exc_info.value
        )
        assert downloads == []

        # Selecting only a GIAB truth file is NOT blocked for commercial use.
        ont_hg002_data.fetch(
            tmp_path / "out", ["HG002_GRCh38_1_22_v4.2.1_benchmark.vcf.gz"]
        )
        assert len(downloads) == 1
        assert urlparse(downloads[0]).hostname == "ftp-trace.ncbi.nlm.nih.gov"

        # fixture and phasing-fixture commands are gated before creating outputs or reading CRAM.
        missing_out = tmp_path / "should_not_be_created"
        monkeypatch.setattr(ont_hg002_data, "FIXTURE", missing_out)
        monkeypatch.setattr(ont_hg002_data, "PHASING_FIXTURE", missing_out)
        with pytest.raises(UsageError) as exc_info:
            ont_hg002_data.fixture(ont_hg002_data.CRAM_URL, str(tmp_path / "ref.fa"))
        assert resource_license("benchmark_ont_hg002").license_url in str(
            exc_info.value
        )
        with pytest.raises(UsageError) as exc_info:
            ont_hg002_data.phasing_fixture(
                ont_hg002_data.CRAM_URL, str(tmp_path / "ref.fa")
            )
        assert resource_license("benchmark_ont_hg002").license_url in str(
            exc_info.value
        )
        assert not missing_out.exists()


def test_clair3_rerio_checkpoint_blocked_for_commercial_non_rerio_allowed(
    tmp_path: Path,
) -> None:
    cfg = _write_config(tmp_path, 'use_type = "commercial"\n')

    # Pinned Rerio model directory (by name).
    rerio_dir = tmp_path / "r1041_e82_400bps_sup_v500"
    rerio_dir.mkdir()
    (rerio_dir / "pileup.pt").write_bytes(b"p")
    (rerio_dir / "full_alignment.pt").write_bytes(b"f")

    # Unrelated non-Rerio HKU model ('ont') and custom unpinned model.
    ont_dir = tmp_path / "ont"
    ont_dir.mkdir()
    ont_pin = clair3_models.pinned_models()["ont"]["files"]
    # Verify custom unpinned model is allowed under commercial use.
    custom_dir = tmp_path / "custom_non_rerio_model"
    custom_dir.mkdir()
    (custom_dir / "pileup.pt").write_bytes(b"custom-pileup")
    (custom_dir / "full_alignment.pt").write_bytes(b"custom-fa")
    assert ont_pin  # sanity check models.json loaded

    # Renamed directory matching a pinned Rerio digest is also caught.
    rerio_files = clair3_models.pinned_models()["r1041_e82_400bps_sup_v500"]["files"]
    assert isinstance(rerio_files, dict)
    rerio_pin_sha = rerio_files["pileup.pt"]
    renamed_rerio = tmp_path / "renamed_model"
    renamed_rerio.mkdir()
    (renamed_rerio / "pileup.pt").write_bytes(b"p")
    (renamed_rerio / "full_alignment.pt").write_bytes(b"f")

    with config.scoped_config(cfg):
        with pytest.raises(UsageError) as exc_info:
            clair3_models.verify_model(rerio_dir)
        assert resource_license("clair3_models_rerio").license_url in str(
            exc_info.value
        )

        # Custom non-Rerio model is NOT blocked for commercial use.
        evidence = clair3_models.verify_model(custom_dir)
        assert evidence["name"] == "custom_non_rerio_model"

        # Renamed Rerio checkpoint detected via digest match is also refused.
        orig_evidence = clair3_models.model_evidence

        def fake_evidence(path: Path) -> dict[str, object]:
            ev = orig_evidence(path)
            if path == renamed_rerio:
                ev["sha256"] = {
                    "pileup.pt": rerio_pin_sha,
                    "full_alignment.pt": "0" * 64,
                }
            return ev

        mp = pytest.MonkeyPatch()
        mp.setattr(clair3_models, "model_evidence", fake_evidence)
        try:
            with pytest.raises(UsageError) as exc_info:
                clair3_models.verify_model(renamed_rerio)
            assert resource_license("clair3_models_rerio").license_url in str(
                exc_info.value
            )
        finally:
            mp.undo()


def test_pgs_metadata_and_local_license_header_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unambiguous licence text classification rules from central policy.
    assert pgs_license_text_allowed_use(
        "Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0)."
    ) == ("personal", "academic")
    assert pgs_license_text_allowed_use(
        "CC BY 4.0. Commercial use needs the authors' permission."
    ) == ("personal", "academic")
    assert pgs_license_text_allowed_use(
        "Commercial use requires a separate license."
    ) == ("personal", "academic")
    assert pgs_license_text_allowed_use(
        "Commercial use requires prior written permission."
    ) == ("personal", "academic")
    assert pgs_license_text_allowed_use(
        "Commercial use requires an Illumina licence."
    ) == ("personal", "academic")
    assert pgs_license_text_allowed_use("Commercial use is not permitted.") == (
        "personal",
        "academic",
    )
    assert pgs_license_text_allowed_use(
        "Academic research only; commercial use requires permission."
    ) == ("academic",)
    assert pgs_license_text_allowed_use(
        "PGS obtained from the Catalog should be cited appropriately. Academic use only."
    ) == ("academic",)
    assert pgs_license_text_allowed_use(
        "Freely available to the academic community for research use."
    ) == ("personal", "academic")
    # Permissive / attribution-only / negated / non-NC / unknown custom licences stay unblocked.
    for unblocked in (
        "Creative Commons Attribution 4.0 International (CC BY 4.0).",
        "Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)",
        "Commercial use requires attribution.",
        "Commercial use requires attribution under this licence.",
        "Commercial use requires citation.",
        "Commercial use requires no additional permission.",
        "Commercial use needs no separate licence.",
        "MIT License",
        "Custom laboratory terms",
        None,
    ):
        assert pgs_license_text_allowed_use(unblocked) is None
        require_allowed_pgs_license_text(unblocked, use_type="commercial")

    # 1. Catalog metadata check happens BEFORE downloading the weights URL,
    #    including boilerplate + appended restriction, while "Commercial use
    #    requires attribution." stays allowed.
    for pgs_id, meta_license, should_block in (
        (
            "PGS999999",
            "Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0).",
            True,
        ),
        (
            "PGS999998",
            "PGS obtained from the Catalog should be cited appropriately. Academic use only.",
            True,
        ),
        (
            "PGS999996",
            "Commercial use requires a separate license.",
            True,
        ),
        (
            "PGS999995",
            "Commercial use requires prior written permission.",
            True,
        ),
        (
            "PGS999994",
            "Commercial use requires an Illumina licence.",
            True,
        ),
        (
            "PGS999997",
            "Commercial use requires attribution.",
            False,
        ),
    ):
        weights_url = (
            f"https://ftp.ebi.ac.uk/pub/databases/spot/pgs/scores/{pgs_id}/h.txt.gz"
        )
        meta_url = f"https://www.pgscatalog.org/rest/score/{pgs_id}/"
        fetched: list[str] = []

        def fake_response(
            address: str,
            *,
            _fetched: list[str] = fetched,
            _meta_url: str = meta_url,
            _weights_url: str = weights_url,
            _meta_license: str = meta_license,
            _pgs_id: str = pgs_id,
            **_kwargs: object,
        ) -> addinfourl:
            _fetched.append(address)
            if address == _meta_url:
                payload = json.dumps(
                    {
                        "ftp_harmonized_scoring_files": {
                            "GRCh38": {"positions": _weights_url}
                        },
                        "license": _meta_license,
                    }
                ).encode()
            else:
                payload = gzip.compress(f"#pgs_id={_pgs_id}\n".encode())
            headers = Message()
            headers["Content-Length"] = str(len(payload))
            return addinfourl(io.BytesIO(payload), headers, address)

        monkeypatch.setattr("wgsextract_cli.core.pgs.http_response", fake_response)
        cfg = _write_config(
            tmp_path, 'use_type = "commercial"\nallow_reference_downloads = true\n'
        )
        with config.scoped_config(cfg):
            if should_block:
                with pytest.raises(UsageError):
                    pgs.catalog_file(pgs_id, "GRCh38", tmp_path / "pgs_cache")
                assert fetched == [meta_url], (
                    "weights URL must not be downloaded when metadata restricts use"
                )
            else:
                out_path = pgs.catalog_file(pgs_id, "GRCh38", tmp_path / "pgs_cache")
                assert out_path.is_file()
                assert fetched == [meta_url, weights_url]

    # 2. Local --scoring-file without #pgs_id checks #license header before scoring
    #    (boilerplate + appended academic-only refused; attribution-only allowed).
    sample_vcf = tmp_path / "sample.vcf.gz"
    sample_vcf.write_bytes(b"fake")
    nc_file = tmp_path / "custom_nc.txt"
    nc_file.write_text(
        "#genome_build=GRCh38\n"
        "#license=Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0)\n"
        "chr_name\tchr_position\teffect_allele\teffect_weight\n"
        "1\t100\tA\t0.1\n",
        encoding="utf-8",
    )
    boilerplate_restricted = tmp_path / "custom_boilerplate_academic.txt"
    boilerplate_restricted.write_text(
        "#genome_build=GRCh38\n"
        "#license=PGS obtained from the Catalog should be cited appropriately. Academic use only.\n"
        "chr_name\tchr_position\teffect_allele\teffect_weight\n"
        "1\t100\tA\t0.1\n",
        encoding="utf-8",
    )
    attr_file = tmp_path / "custom_attr.txt"
    attr_file.write_text(
        "#genome_build=GRCh38\n"
        "#license=Commercial use requires attribution.\n"
        "chr_name\tchr_position\teffect_allele\teffect_weight\n"
        "1\t100\tA\t0.1\n",
        encoding="utf-8",
    )
    ok_file = tmp_path / "custom_ok.txt"
    ok_file.write_text(
        "#genome_build=GRCh38\n"
        "#license=MIT License\n"
        "chr_name\tchr_position\teffect_allele\teffect_weight\n"
        "1\t100\tA\t0.1\n",
        encoding="utf-8",
    )
    with config.scoped_config(cfg):
        with pytest.raises(UsageError, match="CC BY-NC"):
            health_pgs._scoring_files(
                HealthPgsParams(input=sample_vcf, build="GRCh38", scoring_file=nc_file),
                tmp_path,
            )
        with pytest.raises(UsageError, match="Academic use only"):
            health_pgs._scoring_files(
                HealthPgsParams(
                    input=sample_vcf,
                    build="GRCh38",
                    scoring_file=boilerplate_restricted,
                ),
                tmp_path,
            )
        loaded_attr = health_pgs._scoring_files(
            HealthPgsParams(input=sample_vcf, build="GRCh38", scoring_file=attr_file),
            tmp_path,
        )
        assert len(loaded_attr) == 1
        loaded = health_pgs._scoring_files(
            HealthPgsParams(input=sample_vcf, build="GRCh38", scoring_file=ok_file),
            tmp_path,
        )
        assert len(loaded) == 1


def test_configured_use_type_lazy_loads_and_plan_helper_handle_request_enforces_resource_and_analysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 (#5 & #6): configured_use_type() calls ensure_settings_loaded(), and
    plan_helper.handle_request enforces use_type inside scoped_config for both
    resource and analysis downloads (including config defaults)."""
    default_cfg = _write_config(
        tmp_path,
        'use_type = "commercial"\nhaplogrep_tree = "mitotree-rcrs"\n',
    )
    monkeypatch.setattr(config, "default_config_path", lambda: default_cfg)

    # 1. Fresh unloaded config state triggers ensure_settings_loaded() cleanly.
    from wgsextract_cli.core._context_state import ConfigState
    from wgsextract_cli.core.execution_context import bound

    with bound(config=ConfigState(path=None, values={}, loaded=False)):
        assert configured_use_type() == "commercial"

    def _error_payload(resp: plan_helper.HelperResponse) -> plan_helper.ErrorPayload:
        assert resp["ok"] is False
        return cast(plan_helper.ErrorResponse, resp)["error"]

    # 2. handle_request with NO explicit config_path uses default commercial config
    #    and refuses restricted resource download (cadd) with HTTP 403.
    res = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {"kind": "resource", "id": "cadd", "options": {}},
            "context": {
                "allowed": [str(tmp_path)],
                "default_outdir": str(tmp_path),
            },
        }
    )
    err = _error_payload(res)
    assert err["status"] == 403
    assert err["code"] == "use_type_disallowed"
    assert resource_license("cadd").license_url in err["message"]

    # 3. handle_request with kind="analysis" refuses lineage/mt when config default
    #    haplogrep_tree="mitotree-rcrs" is selected under commercial use.
    sample_vcf = tmp_path / "sample.vcf.gz"
    sample_vcf.write_bytes(b"fake")
    mt_res = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {"input": str(sample_vcf), "outdir": str(tmp_path)},
            },
            "context": {
                "allowed": [str(tmp_path)],
                "default_outdir": str(tmp_path),
            },
        }
    )
    mt_err = _error_payload(mt_res)
    assert mt_err["status"] == 403
    assert mt_err["code"] == "use_type_disallowed"
    assert resource_license("mitotree_rcrs").license_url in mt_err["message"]

    # 4. handle_request with kind="analysis" refuses health/pgs for PGS000027.
    pgs_res = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "health/pgs",
                "options": {
                    "input": str(sample_vcf),
                    "build": "GRCh38",
                    "pgs_id": "PGS000027",
                    "outdir": str(tmp_path),
                },
            },
            "context": {
                "allowed": [str(tmp_path)],
                "default_outdir": str(tmp_path),
            },
        }
    )
    pgs_err = _error_payload(pgs_res)
    assert pgs_err["status"] == 403
    assert pgs_err["code"] == "use_type_disallowed"
    assert "https://www.pgscatalog.org/rest/score/PGS000027/" in pgs_err["message"]

    # 5. Explicitly selecting unrestricted phylotree-fu-rcrs is NOT refused by use_type.
    ok_mt = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "lineage/mt",
                "options": {
                    "input": str(sample_vcf),
                    "tree": "phylotree-fu-rcrs",
                    "outdir": str(tmp_path),
                },
            },
            "context": {
                "allowed": [str(tmp_path)],
                "default_outdir": str(tmp_path),
            },
        }
    )
    if ok_mt["ok"] is False:
        assert _error_payload(ok_mt)["code"] != "use_type_disallowed"

    # 6. Out-of-scope cached PGS metadata symlink is refused by dl_guard and NEVER read.
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside"
    allowed_dir.mkdir()
    outside_dir.mkdir()
    scoped_vcf = allowed_dir / "sample.vcf.gz"
    scoped_vcf.write_bytes(b"fake")
    outside_secret = outside_dir / "secret.json"
    outside_secret.write_text(
        json.dumps(
            {
                "license": "Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0)."
            }
        ),
        encoding="utf-8",
    )
    pgs_cache = allowed_dir / "pgs_catalog"
    pgs_cache.mkdir()
    escaped_link = pgs_cache / "PGS999991.json"
    escaped_link.symlink_to(outside_secret)

    # Guard must ignore out-of-scope symlink (so it does NOT read outside_secret).
    escaped_res = plan_helper.handle_request(
        {
            "action": "prepare_public_download",
            "body": {
                "kind": "analysis",
                "id": "health/pgs",
                "options": {
                    "input": str(scoped_vcf),
                    "build": "GRCh38",
                    "pgs_id": "PGS999991",
                    "outdir": str(allowed_dir),
                },
            },
            "context": {
                "allowed": [str(allowed_dir)],
                "default_outdir": str(allowed_dir),
            },
        }
    )
    if escaped_res["ok"] is False:
        assert _error_payload(escaped_res)["code"] != "use_type_disallowed"


def test_acmg_preflights_before_probing_and_allows_unrestricted_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 (#7): ref acmg-data checks only the actual needed work set BEFORE
    probing remote hosts (including --dry-run --download), keeps offline --dry-run
    unblocked, and does not block an unrestricted repair step."""
    cfg = _write_config(tmp_path, 'use_type = "commercial"\n')
    probed: list[str] = []

    def fail_if_probed(req: object, **_kwargs: object) -> object:
        probed.append(str(req))
        raise AssertionError("network probe should not be called")

    monkeypatch.setattr(_acmg_data_plan, "http_response", fail_if_probed)
    with config.scoped_config(cfg):
        with pytest.raises(UsageError) as exc_info:
            ref_acmg_data.run_acmg_data(
                RefAcmgDataParams(ref=tmp_path, chromosomes="chr22", download=True)
            )
        assert resource_license("revel").license_url in str(exc_info.value)
        assert probed == [], (
            "must refuse restricted ACMG work before probing remote hosts"
        )

        # --dry-run --download (probe=True) also refuses restricted work before probing!
        with pytest.raises(UsageError) as exc_info:
            ref_acmg_data.run_acmg_data(
                RefAcmgDataParams(
                    ref=tmp_path, chromosomes="chr22", download=True, dry_run=True
                )
            )
        assert resource_license("revel").license_url in str(exc_info.value)
        assert probed == []

        # Offline --dry-run (download=False) remains unblocked.
        ref_acmg_data.run_acmg_data(
            RefAcmgDataParams(
                ref=tmp_path, chromosomes="chr22", download=False, dry_run=True
            )
        )
        assert probed == []

        # When only unrestricted steps (e.g. gff3) are needed, commercial use is NOT blocked.
        unrestricted_plan = _acmg_data_plan.Plan(
            reflib=tmp_path,
            sa_dir=tmp_path / "sa",
            release="116",
            chromosomes=["chr22"],
            spliceai=None,
            steps=[_acmg_data_plan.Step(name="gff3", source="gff3", download=100)],
        )
        monkeypatch.setattr(
            acmg_data, "make_plan", lambda *_args, **_kwargs: unrestricted_plan
        )
        with pytest.raises(UsageError, match="ACMG reference data missing"):
            ref_acmg_data.run_acmg_data(
                RefAcmgDataParams(ref=tmp_path, chromosomes="chr22", download=False)
            )


def test_haplogrep_ensure_trees_preflights_atomically_before_any_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 (#7 & #8): ensure_trees and run_haplogrep_reference refuse atomically
    before downloading earlier trees."""
    cfg = _write_config(tmp_path, 'use_type = "commercial"\n')
    downloads: list[str] = []

    def fail_download(*args: object, **kwargs: object) -> bool:
        downloads.append(str(args[0]))
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.ref_library.downloads.download_file", fail_download
    )
    with config.scoped_config(cfg):
        with pytest.raises(UsageError) as exc_info:
            haplogrep_trees.ensure_trees(
                ("phylotree-fu-rcrs", "mitotree-rcrs"), tmp_path / "reflib"
            )
        assert resource_license("mitotree_rcrs").license_url in str(exc_info.value)
        assert downloads == []
        assert not (tmp_path / "reflib" / "haplogrep3").exists()

        # Command entry point run_haplogrep_reference refuses atomically with zero downloads.
        with pytest.raises(UsageError) as exc_info:
            library_commands.run_haplogrep_reference(
                RefHaplogrepParams(ref=tmp_path / "reflib")
            )
        assert resource_license("mitotree_rcrs").license_url in str(exc_info.value)
        assert downloads == []
        assert not (tmp_path / "reflib" / "haplogrep3").exists()
