"""Tests for scripts.ci_native_upstream_watch (PROD-14)."""

from __future__ import annotations

from pathlib import Path

from scripts import ci_native_upstream_watch as watch

CI_POLICY = True


def test_normalize_tag_strips_v_prefixes() -> None:
    assert watch.normalize_tag("v1.24.1") == "1.24.1"
    assert watch.normalize_tag("v.2.0.5") == "2.0.5"
    assert watch.normalize_tag("V0.19.0") == "0.19.0"
    assert watch.normalize_tag("2.28") == "2.28"


def test_load_upstream_pins_and_locked_hts_from_repo() -> None:
    pins = watch.load_upstream_pins()
    assert pins
    assert all(pin.repository and pin.ref for pin in pins)

    locked = watch.load_locked_hts_versions()
    assert set(locked) == {"htslib", "samtools", "bcftools"}
    assert all(locked[pkg] for pkg in ("htslib", "samtools", "bcftools"))


def test_evaluate_detects_drift_commit_pins_and_advisories(tmp_path: Path) -> None:
    (tmp_path / "native").mkdir()
    (tmp_path / "native" / "upstream.toml").write_text(
        "[[source]]\n"
        'build = "htslib"\n'
        'repository = "samtools/htslib"\n'
        'ref = "1.24"\n'
        'recipes = ["native/htslib.recipe"]\n\n'
        "[[source]]\n"
        'build = "bwa-mem3"\n'
        'repository = "fg-labs/bwa-mem3"\n'
        'ref = "v0.19.0"\n'
        'recipes = ["native/bwa-mem3.recipe"]\n\n'
        "[[source]]\n"
        'build = "pinned-commit"\n'
        'repository = "example/tool"\n'
        'ref = "0123456789abcdef0123456789abcdef01234567"\n'
        'recipes = ["native/tool.recipe"]\n',
        encoding="utf-8",
    )
    (tmp_path / "pixi.lock").write_text(
        "  - conda: https://conda.anaconda.org/bioconda/linux-64/htslib-1.24-h000_0.conda\n"
        "  - conda: https://conda.anaconda.org/bioconda/linux-64/samtools-1.25-h000_0.conda\n",
        encoding="utf-8",
    )

    latest_tags = {
        "samtools/htslib": "1.25",
        "fg-labs/bwa-mem3": "0.19.0",
    }

    def fake_osv(name: str, version: str) -> list[watch.Advisory]:
        if name == "htslib" and version == "1.24":
            return [
                watch.Advisory(
                    source="OSV",
                    id="CVE-2026-0001",
                    target="htslib",
                    version="1.24",
                    summary="Heap overflow fixed in 1.24.1",
                    url="https://osv.dev/vulnerability/CVE-2026-0001",
                )
            ]
        return []

    drift, locked, advisories = watch.evaluate(
        tmp_path,
        tag_fetcher=lambda repo: latest_tags.get(repo),
        osv_querier=fake_osv,
        ghsa_querier=lambda _repo, _ver: [],
    )
    by_build = {item.build: item for item in drift}
    assert by_build["htslib"].status == "drifted"
    assert by_build["htslib"].latest == "1.25"
    assert by_build["bwa-mem3"].status == "current"
    assert by_build["pinned-commit"].status == "commit-pin"
    assert locked == {"htslib": ["1.24"], "samtools": ["1.25"]}
    # Deduplicated across upstream.toml pin and pixi.lock htslib 1.24.
    assert len(advisories) == 1
    assert advisories[0].id == "CVE-2026-0001"

    report = watch.render_report(drift, locked, advisories)
    assert watch.ISSUE_MARKER in report
    assert "Drifted native pins:** 1 of 3" in report
    assert "samtools/htslib" in report
    assert "CVE-2026-0001" in report
    assert "htslib" in report and "1.24" in report
