"""Tests and ratchet checks for scripts/check_terminology.py."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from scripts.check_terminology import (
    ALLOWLIST,
    BASELINE,
    ROOT,
    AllowlistEntry,
    apply_allowlist,
    check_baseline_monotonic,
    check_ratchet,
    load_allowlist,
    load_baseline,
    load_rules,
    main,
    scan_markdown_file,
    scan_text,
    scan_toml_file,
)
from scripts.ci_select_tests import ci_path, ci_test_targets
from scripts.ci_test_dependencies import docs_test_targets

if TYPE_CHECKING:
    from pathlib import Path

CI_POLICY = True
REPOSITORY_GUARD = True

# Ratchet ceiling for scripts/check_terminology_baseline.json. Lower this number
# as baseline entries are cleaned up; never raise it for existing rules.
MAX_BASELINE_VIOLATIONS = 118


def test_terminology_baseline_is_current() -> None:
    assert main([]) == 0


def test_baseline_total_does_not_exceed_ratchet_ceiling() -> None:
    current = load_baseline(ROOT / BASELINE)
    total = sum(sum(counts.values()) for counts in current.values())
    assert total <= MAX_BASELINE_VIOLATIONS


def test_rules_load_from_docs_as_single_source_of_truth() -> None:
    rules = load_rules(ROOT)
    by_id = {rule.id: rule for rule in rules}
    assert {
        "ancestry-proportion",
        "ancestral-divisions",
        "generic-kit",
        "autosomal-test",
        "dna-test-files",
        "reference-build-conflation",
        "ai-marketing-verbs",
        "ai-marketing-adjectives",
        "ai-contrast-formula",
        "ai-chatty-opener",
        "app-plumbing-terms",
        "app-plumbing-raw-enum",
        "app-plumbing-op-name",
        "policy-button-offline",
        "emoji-in-ui",
    } <= set(by_id)
    assert by_id["generic-kit"].source == "docs/terminology.md"
    assert by_id["ai-marketing-verbs"].source == "docs/ai-isms.md"


def test_scoped_exceptions_are_respected(tmp_path: Path) -> None:
    rules = load_rules(ROOT)

    # Vendor/format names and literal CLI flags are allowed; generic kit is flagged.
    allowed_kit_text = (
        "Generate CombinedKit with --kit or compare in DNA Kit Studio, "
        "Y-STR Kit, WebKit, STRkit and modkit."
    )
    assert (
        scan_text(allowed_kit_text, path="docs/a.md", scope="docs", line=1, rules=rules)
        == []
    )
    flagged_kit = scan_text(
        "Export a consumer DNA kit or two kits.",
        path="docs/a.md",
        scope="docs",
        line=2,
        rules=rules,
    )
    assert [f.rule for f in flagged_kit] == ["generic-kit", "generic-kit"]

    # 'proportion' is allowed outside ancestry, flagged inside ancestry context.
    assert (
        scan_text(
            "The proportion of mapped reads is 99%.",
            path="docs/qc.md",
            scope="docs",
            line=1,
            rules=rules,
        )
        == []
    )
    ancestry_hits = scan_text(
        "Estimate admixture proportions for K=7.",
        path="docs/ancestry.md",
        scope="docs",
        line=1,
        rules=rules,
    )
    assert [f.rule for f in ancestry_hits] == ["ancestry-proportion"]

    # Real preview features, platform labels, and call/no-call are allowed in GUI strings.
    gui_ok = "Preview report for Illumina or ONT (map-ont) with call/no-call counts."
    assert (
        scan_text(
            gui_ok,
            path="gui/resources/BuiltinStrings/strings.en.toml",
            scope="gui-strings",
            line=1,
            rules=rules,
        )
        == []
    )
    # Raw lowercase enum values, op names, plumbing terms and emoji are flagged in GUI strings.
    gui_bad = scan_text(
        "Run call/small on illumina or ont via the job server 🚀",
        path="gui/resources/BuiltinStrings/strings.en.toml",
        scope="gui-strings",
        line=1,
        rules=rules,
    )
    assert {f.rule for f in gui_bad} == {
        "app-plumbing-op-name",
        "app-plumbing-raw-enum",
        "app-plumbing-terms",
        "emoji-in-ui",
    }
    # CLI help and docs may mention the CLI and runtime.
    assert (
        scan_text(
            "The WGS Extract CLI runtime runs offline.",
            path="docs/usage.md",
            scope="docs",
            line=1,
            rules=rules,
        )
        == []
    )

    # Next-generation sequencing (NGS) is allowed; marketing 'next-generation' is flagged.
    assert (
        scan_text(
            "Standards for next-generation sequencing.",
            path="docs/qc.md",
            scope="docs",
            line=1,
            rules=rules,
        )
        == []
    )
    assert [
        f.rule
        for f in scan_text(
            "A next-generation workflow.",
            path="site_src/index.html",
            scope="site",
            line=1,
            rules=rules,
        )
    ] == ["ai-marketing-adjectives"]

    # Reference build conflation vs distinct build mentions.
    assert (
        scan_text(
            "GRCh37 and hg19 differ in chromosome naming; use build 37 or GRCh37.",
            path="docs/ref.md",
            scope="docs",
            line=1,
            rules=rules,
        )
        == []
    )
    conflated = scan_text(
        "Supports GRCh37 (hg19), hg19/GRCh37 and GRCh38/hg38.",
        path="docs/ref.md",
        scope="docs",
        line=1,
        rules=rules,
    )
    assert len(conflated) == 3
    assert all(f.rule == "reference-build-conflation" for f in conflated)

    # Markdown fenced code blocks and inline code spans are ignored.
    md = tmp_path / "guide.md"
    md.write_text(
        "Pass `--kit` or inspect the `kit` field.\n"
        "```\n"
        "GRCh37/hg19 kit\n"
        "```\n"
        "Use a microarray file instead of a kit.\n",
        encoding="utf-8",
    )
    md_findings = scan_markdown_file(
        md, relative="docs/guide.md", scope="docs", rules=rules
    )
    assert [(f.line, f.rule, f.match) for f in md_findings] == [
        (5, "generic-kit", "kit")
    ]

    # TOML key context activates ancestry-proportion even when value omits 'ancestry'.
    toml_file = tmp_path / "strings.en.toml"
    toml_file.write_text(
        '"next.ancestry.interval" = "Uncertainty of the estimated proportion."\n'
        '"next.qc.mapped" = "Proportion of mapped reads."\n',
        encoding="utf-8",
    )
    toml_findings = scan_toml_file(
        toml_file,
        relative="gui/resources/BuiltinStrings/strings.en.toml",
        scope="gui-strings",
        rules=rules,
    )
    assert [(f.location, f.rule) for f in toml_findings] == [
        ("next.ancestry.interval", "ancestry-proportion")
    ]


def test_allowlist_requires_reason_and_catches_stale_entries(tmp_path: Path) -> None:
    rules = load_rules(ROOT)
    bad = tmp_path / "allowlist.json"
    bad.write_text(
        json.dumps(
            {
                "exceptions": [
                    {
                        "path": "docs/a.md",
                        "rule": "generic-kit",
                        "match": "kit",
                        "reason": "   ",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reason"):
        load_allowlist(bad)

    findings = scan_text(
        "A saliva kit collected in 2010.",
        path="docs/a.md",
        scope="docs",
        line=1,
        rules=rules,
    )
    entries = (
        AllowlistEntry(
            path="docs/a.md",
            rule="generic-kit",
            match="kit",
            contains="saliva kit",
            reason="Physical collection kit.",
            count=1,
        ),
    )
    remaining, stale = apply_allowlist(findings, entries)
    assert remaining == []
    assert stale == []

    # An over-broad or leftover allowlist entry is flagged as stale.
    stale_entries = (
        AllowlistEntry(
            path="docs/a.md",
            rule="generic-kit",
            match="kit",
            reason="Physical collection kit.",
            count=2,
        ),
    )
    _, stale_errors = apply_allowlist(findings, stale_entries)
    assert stale_errors == [
        "docs/a.md: stale allowlist entry for [generic-kit] 'kit': matched 1 of 2; lower count to 1"
    ]


def test_ratchet_rejects_new_violations_and_requires_shrinking_stale_baseline() -> None:
    rules = load_rules(ROOT)
    findings = scan_text(
        "Use a kit for GRCh37/hg19.",
        path="docs/a.md",
        scope="docs",
        line=4,
        rules=rules,
    )
    baseline = {
        "docs/a.md": {
            "generic-kit": 1,
            "reference-build-conflation": 1,
        }
    }
    assert check_ratchet(findings, baseline) == []

    # New violation beyond baseline fails.
    more = findings + scan_text(
        "Another kit here.",
        path="docs/a.md",
        scope="docs",
        line=5,
        rules=rules,
    )
    new_errors = check_ratchet(more, baseline)
    assert any("2 violation(s) of [generic-kit] (baseline 1)" in e for e in new_errors)

    # Shrinking observed count without lowering baseline fails.
    fewer = [f for f in findings if f.rule == "generic-kit"]
    stale_errors = check_ratchet(fewer, baseline)
    assert stale_errors == [
        "docs/a.md: stale baseline for [reference-build-conflation]: 0 violation(s) (baseline 1); remove the entry"
    ]


def test_baseline_only_shrinks_monotonic_ratchet() -> None:
    previous = {
        "docs/a.md": {"generic-kit": 3},
        "docs/b.md": {"reference-build-conflation": 2},
    }
    shrunk = {
        "docs/a.md": {"generic-kit": 2},
        "docs/b.md": {"reference-build-conflation": 2},
    }
    assert check_baseline_monotonic(previous, shrunk) == []

    # Growing an existing file or adding a new file for an existing rule fails.
    grown = {
        "docs/a.md": {"generic-kit": 4},
        "docs/c.md": {"reference-build-conflation": 1},
    }
    assert check_baseline_monotonic(previous, grown) == [
        "docs/a.md: baseline for [generic-kit] grew from 3 to 4",
        "docs/c.md: baseline for [reference-build-conflation] grew from 0 to 1",
    ]

    assert check_baseline_monotonic(previous, {"docs/a.md": {"other-rule": 2}}) == [
        "docs/a.md: baseline for [other-rule] grew from 0 to 2"
    ]


def test_terminology_check_shrink_from_git_rejects_rebaselining(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI Test")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    docs = tmp_path / "docs"
    docs.mkdir()
    for name in ("terminology.md", "ai-isms.md"):
        shutil.copyfile(ROOT / "docs" / name, docs / name)
    git("add", ".")
    git("commit", "-qm", "before terminology baseline")
    before_rollout = git("rev-parse", "HEAD")
    baseline = tmp_path / BASELINE
    baseline.parent.mkdir()
    baseline.write_text("{}\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "terminology rules with zero violations")
    args = ["--root", str(tmp_path)]
    (docs / "guide.md").write_text("Export a consumer DNA kit.\n", encoding="utf-8")
    assert main([*args, "--update-baseline"]) == 0
    assert main(args) == 0  # The working tree baseline alone conceals the growth.
    assert main([*args, "--check-shrink-from", f"git:{before_rollout}"]) == 0
    assert main([*args, "--check-shrink-from", "git:HEAD"]) == 1
    assert "baseline for [generic-kit] grew from 0 to 1" in capsys.readouterr().err


def test_terminology_guard_routes_to_ci_policy() -> None:
    for path in (
        "scripts/check_terminology.py",
        ALLOWLIST.as_posix(),
        BASELINE.as_posix(),
    ):
        assert ci_path(path)
        assert "tests/test_check_terminology.py" in ci_test_targets([path])
    assert "tests/test_check_terminology.py" in docs_test_targets(["README.md"])


def test_2871_site_templates_and_download_script_are_checked(tmp_path: Path) -> None:
    from scripts.check_terminology import scan_repository

    source = tmp_path / "site_src"
    (source / "static").mkdir(parents=True)
    (source / "index.html").write_text(
        "<p>Supercharge your workflow.</p>", encoding="utf-8"
    )
    (source / "static/get.js").write_text(
        'hint.textContent = "Select a DNA kit";', encoding="utf-8"
    )
    findings = scan_repository(tmp_path, load_rules())
    assert {(item.path, item.rule) for item in findings} == {
        ("site_src/index.html", "ai-marketing-verbs"),
        ("site_src/static/get.js", "generic-kit"),
    }


def test_nested_fences_do_not_hide_following_prose(tmp_path):
    target = tmp_path / "example.md"
    target.write_text(
        "````markdown\n```\nLeverage your kit.\n```\n````\nLeverage your kit.\n"
    )
    found = scan_markdown_file(
        target, relative="docs/example.md", scope="docs", rules=load_rules(ROOT)
    )
    assert found and {item.line for item in found} == {6}


def test_inline_backticks_do_not_hide_prohibited_prose(tmp_path):
    target = tmp_path / "example.md"
    target.write_text("```a``` text\n```b``` text\nLeverage your kit.\n")
    found = scan_markdown_file(
        target, relative="docs/example.md", scope="docs", rules=load_rules(ROOT)
    )
    assert found and {item.line for item in found} == {3}
