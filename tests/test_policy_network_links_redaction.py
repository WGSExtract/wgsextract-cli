"""Slice 2 regressions: Python network policy, external-link allowlists, and redaction."""

from __future__ import annotations

from wgsextract_cli.commands import _help_topics
from wgsextract_cli.commands.report import hirisplex
from wgsextract_cli.core import docs_links, lineage_links, network_policy
from wgsextract_cli.core.issue_report import redaction
from wgsextract_cli.core.settings_schema import Settings
from wgsextract_cli.policy import load_default_policy
from wgsextract_cli.server.openapi import openapi_document


def test_network_policy_uses_central_policy_modes_and_rank() -> None:
    modes = load_default_policy().network_links.network_modes

    assert network_policy.ORDERED_NETWORK_MODES == modes.ordered_modes
    assert network_policy.DEFAULT_NETWORK_MODE == modes.default_cli_mode
    assert Settings().network_mode == modes.default_cli_mode

    assert network_policy.network_mode_rank("off") == 0
    assert network_policy.network_mode_rank("low") == 1
    assert network_policy.network_mode_rank("full") == 2
    # Fail-closed on unknown mode names.
    assert network_policy.network_mode_rank("unknown") == 0

    assert network_policy.more_restrictive_network_mode("full", "low") == "low"
    assert network_policy.more_restrictive_network_mode("low", "off") == "off"
    assert network_policy.more_restrictive_network_mode("off", "full") == "off"
    assert network_policy.more_restrictive_network_mode("full", "full") == "full"


def test_docs_links_and_http_api_use_canonical_wgse_bio_host() -> None:
    docs = load_default_policy().network_links.docs

    assert docs_links.SITE_BASE_URL == docs.site_base_url
    assert docs_links.CLI_DOCS_BASE_URL == docs.cli_docs_base_url
    assert docs_links.APP_DOCS_BASE_URL == docs.app_docs_base_url
    assert docs_links.APP_DEVDOCS_BASE_URL == docs.app_devdocs_base_url
    assert docs_links.DIAGNOSTIC_DOC == docs.diagnostic_doc
    assert docs_links.DOCUMENTED_WARNINGS == frozenset(docs.documented_warnings)
    assert "wgsextract.github.io" not in docs_links.SITE_BASE_URL

    openapi = openapi_document("http://127.0.0.1:8765")
    description = openapi["info"]["description"]
    assert f"{docs.site_base_url}/api.html" in description
    assert "wgsextract.github.io" not in description

    for topic_name, topic in _help_topics.HELP_TOPICS.items():
        assert "wgsextract.github.io" not in topic.body, (
            f"help topic {topic_name} still references stale wgsextract.github.io"
        )
    assert (
        f"{docs.site_base_url}/api.html" in _help_topics.HELP_TOPICS["scripting"].body
    )


def test_lineage_links_match_central_policy_with_yfull_hras_ftdna_parity() -> None:
    lineage = load_default_policy().network_links.lineage_links

    assert lineage_links._MAX_HAPLOGROUP_LENGTH == lineage.max_haplogroup_length
    assert lineage_links._UNKNOWN_HAPLOGROUPS == frozenset(
        item.casefold() for item in lineage.unknown_haplogroups
    )

    y_links = lineage_links.tree_links("J-ZS241")
    assert y_links == [
        ("YFull", "https://www.yfull.com/tree/J-ZS241/"),
        ("HRAS", "https://hras.yseq.net/?dna_type=y&hg=J-ZS241"),
        ("FTDNA", "https://discover.familytreedna.com/y-dna/J-ZS241/classic"),
    ]

    mt_links = lineage_links.tree_links("H1a+152", mitochondrial=True)
    assert mt_links == [
        ("PhyloTree", "https://www.phylotree.org/tree/R0.htm"),
        ("HRAS mtDNA", "https://hras.yseq.net/?dna_type=mt&hg=H1a%2B152"),
        ("FTDNA mtDNA", "https://discover.familytreedna.com/mtdna/H1a%2B152/classic"),
    ]

    assert lineage_links.tree_links_for("ftdna", "R-M269") == [
        ("FTDNA", "https://discover.familytreedna.com/y-dna/R-M269/classic"),
    ]
    assert lineage_links.tree_links_for("isogg", "R-M269") == [
        ("ISOGG", "https://isogg.org/tree/ISOGG_HapgrpR.html"),
    ]
    assert lineage_links.tree_links_for("yfull", "R-M269") == [
        ("YFull", "https://www.yfull.com/tree/R-M269/"),
        ("HRAS", "https://hras.yseq.net/?dna_type=y&hg=R-M269"),
    ]
    assert lineage_links.tree_links_for("mitotree-rcrs", "H1a", mitochondrial=True) == [
        ("FTDNA mtDNA", "https://discover.familytreedna.com/mtdna/H1a/classic"),
    ]
    assert lineage_links.tree_links_for(
        "yfull-mtree-rcrs", "H1a", mitochondrial=True
    ) == [("YFull mtDNA", "https://www.yfull.com/mtree/H1a/")]
    assert lineage_links.tree_links_for("phylotree", "H1a", mitochondrial=True) == [
        ("PhyloTree", "https://www.phylotree.org/tree/R0.htm"),
        ("HRAS mtDNA", "https://hras.yseq.net/?dna_type=mt&hg=H1a"),
    ]


def test_hirisplex_url_and_disclosure_come_from_central_policy() -> None:
    resolved = load_default_policy()
    ext = resolved.network_links.external_tools

    assert hirisplex.CALCULATOR_URL == ext.hirisplex_calculator_url
    assert hirisplex.DISCLOSURE == resolved.resolved_texts[ext.hirisplex_disclosure_key]


def test_issue_report_redaction_honors_policy_settings() -> None:
    pr = load_default_policy().privacy_redaction.problem_report

    assert redaction._MIN_USERNAME_LENGTH == pr.min_username_length
    assert redaction._REDACT_HOME_DIR is pr.redact_home_dir
    assert redaction._REDACT_USERNAME is pr.redact_username

    synthetic_home = "/srv/profiles/alice"
    r = redaction.Redactor(home=synthetic_home, users=("alice", "al"))
    cleaned = r.text(f"Home {synthetic_home}/work owned by alice and al")
    assert synthetic_home not in cleaned
    assert "alice" not in cleaned
    assert "<user>" in cleaned
    # 2-char username below policy min_username_length (3) is not replaced as bare word.
    assert " al" in cleaned
