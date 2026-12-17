"""Slice 3 regressions: centralized clinical disclaimers, (region, locale) cascade, and policy_region."""

from __future__ import annotations

from pathlib import Path

import pytest

from wgsextract_cli.core import (
    _confidence_reporting,
    acmg,
    config,
    panel_spec,
    personal_report,
    pgs,
    variant_confidence,
)
from wgsextract_cli.core._confidence_rules import Thresholds
from wgsextract_cli.core.personal_report import rendering
from wgsextract_cli.core.personal_report.medication_review import (
    DISCLAIMER as MED_DISCLAIMER,
)
from wgsextract_cli.core.personal_report.medication_review import (
    NOT_PRESCRIPTION as MED_NOT_PRESCRIPTION,
)
from wgsextract_cli.core.personal_report.mitochondrial import (
    _NOTES as MITO_NOTES,
)
from wgsextract_cli.core.personal_report.mitochondrial import (
    ADVISORY as MITO_ADVISORY,
)
from wgsextract_cli.core.personal_report.mitochondrial import (
    mitochondrial_advisory,
)
from wgsextract_cli.core.settings_schema import SETTINGS, Settings
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import (
    clinical_disclaimer,
    default_clinical_disclaimer,
    health_gate_policy,
    is_health_gated_task,
    load_default_policy,
    load_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_python_clinical_constants_match_central_policy() -> None:
    disclaimers = load_default_policy().resolved_disclaimers

    assert acmg.DISCLAIMER == disclaimers["acmg"]
    assert _confidence_reporting.DISCLAIMER == disclaimers["confidence"]
    assert variant_confidence.DISCLAIMER == disclaimers["confidence"]
    assert pgs.DISCLAIMER == disclaimers["pgs"]
    assert panel_spec.DISCLAIMER == disclaimers["panel"]
    assert rendering.NOT_DIAGNOSIS == disclaimers["report_not_diagnosis"]
    assert rendering.RESEARCH_ONLY == disclaimers["report_research_only"]
    assert MED_NOT_PRESCRIPTION == disclaimers["medication_not_prescription"]
    assert MED_DISCLAIMER == disclaimers["medication_review"]
    assert MITO_ADVISORY == disclaimers["mitochondrial_advisory"]
    assert MITO_NOTES["aminoglycoside"] == disclaimers["mitochondrial_aminoglycoside"]
    assert MITO_NOTES["disease"] == disclaimers["mitochondrial_disease"]
    assert personal_report.DISCLAIMER.endswith(disclaimers["confidence"])

    # Owner-approved #3: zero hardcoded US-only CLIA/CAP in _confidence_reporting.py.
    confidence_src = (
        REPO_ROOT / "src" / "wgsextract_cli" / "core" / "_confidence_reporting.py"
    ).read_text(encoding="utf-8")
    assert "CLIA/CAP" not in confidence_src
    assert "CLIA/CAP" not in _confidence_reporting.DISCLAIMER
    assert "accredited clinical laboratory" in _confidence_reporting.DISCLAIMER

    # ACMG opt-in refusal uses policy rule flag and disclaimer text.
    with pytest.raises(UsageError, match="--research-acmg") as exc_info:
        acmg.require_opt_in(False)
    assert disclaimers["acmg"] in str(exc_info.value)


@pytest.mark.parametrize(
    ("region", "locale", "expected_snippet", "forbidden_snippet"),
    [
        (
            "default",
            "en",
            "accredited clinical laboratory before acting on it.",
            "CLIA/CAP",
        ),
        ("US", "en", "CLIA/CAP-certified", "ISO 15189"),
        ("EU", "en", "ISO 15189-accredited", "CLIA/CAP"),
        ("GB", "en", "UKAS / ISO 15189-accredited", "CLIA/CAP"),
        ("EU", "de", "akkreditierten klinischen Labor", "CLIA/CAP"),
        ("EU", "fr", "laboratoire clinique accrédité", "CLIA/CAP"),
        ("default", "pt-BR", "laboratório clínico acreditado", "CLIA/CAP"),
    ],
)
def test_clinical_disclaimer_resolves_across_regions_and_locales(
    region: str,
    locale: str,
    expected_snippet: str,
    forbidden_snippet: str,
) -> None:
    expected = load_policy(region=region, locale=locale).resolved_disclaimers[
        "confidence"
    ]
    resolved = clinical_disclaimer("confidence", region=region, locale=locale)
    assert resolved == expected
    assert (
        _confidence_reporting.confidence_disclaimer(region=region, locale=locale)
        == expected
    )
    assert expected_snippet in resolved
    assert forbidden_snippet not in resolved


def test_confidence_and_report_disclaimers_honor_os_locale_and_config_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert Settings().policy_region is None
    assert "policy_region" in SETTINGS

    # Clear POSIX locale env first so tests are deterministic on any host.
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(key, raising=False)

    # 1. Offline OS locale detection (no config.toml override).
    neutral_cfg = tmp_path / "neutral.toml"
    neutral_cfg.write_text("", encoding="utf-8")
    with config.scoped_config(neutral_cfg):
        monkeypatch.setenv("LC_ALL", "C")
        summary = _confidence_reporting.ConfidenceSummary(
            caller="gatk",
            thresholds=Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30),
        )
        default_text = summary.details(None, "calls")["disclaimer"]
        assert "CLIA/CAP" not in default_text
        assert "accredited clinical laboratory before acting on it." in default_text

        monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
        assert "CLIA/CAP-certified" in summary.details(None, "calls")["disclaimer"]

        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        assert "ISO 15189-accredited" in summary.details(None, "calls")["disclaimer"]

        monkeypatch.setenv("LC_ALL", "en_GB.UTF-8")
        assert (
            "UKAS / ISO 15189-accredited"
            in summary.details(None, "calls")["disclaimer"]
        )

    # 2. config.toml policy_region override takes precedence over OS locale.
    gb_cfg = tmp_path / "gb.toml"
    gb_cfg.write_text('policy_region = "GB"\n', encoding="utf-8")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    with config.scoped_config(gb_cfg):
        summary = _confidence_reporting.ConfidenceSummary(
            caller="gatk",
            thresholds=Thresholds(min_depth=10, high_depth=20, min_gq=20, high_gq=30),
        )
        details_disclaimer = summary.details(None, "calls")["disclaimer"]
        assert "UKAS / ISO 15189-accredited" in details_disclaimer
        assert "CLIA/CAP" not in details_disclaimer

        tsv_path = tmp_path / "calls.tsv"
        _confidence_reporting.write_table(tsv_path, summary)
        header = tsv_path.read_text(encoding="utf-8")
        assert f"# {details_disclaimer}\n" in header

        assert "UKAS / ISO 15189-accredited" in mitochondrial_advisory()
        assert "UKAS / ISO 15189-accredited" in personal_report.report_disclaimer()

    # 3. Invalid policy_region in config.toml fails closed on load.
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('policy_region = "MARS"\n', encoding="utf-8")
    with pytest.raises(Exception, match="policy_region"):
        with config.scoped_config(bad_cfg):
            config.load_config()


def test_unknown_clinical_disclaimer_and_health_gate_helpers() -> None:
    with pytest.raises(KeyError, match="Unknown clinical disclaimer"):
        default_clinical_disclaimer("no_such_disclaimer")
    with pytest.raises(KeyError, match="Unknown clinical disclaimer"):
        clinical_disclaimer("no_such_disclaimer", region="US")

    hg = health_gate_policy()
    assert hg.consent_version >= 1
    assert is_health_gated_task("personal-report") is True
    assert is_health_gated_task("report-changes") is True
    assert is_health_gated_task("medicines") is True
    assert is_health_gated_task("pgs") is True
    assert is_health_gated_task("panel-audit") is False
    assert is_health_gated_task("roh") is False
