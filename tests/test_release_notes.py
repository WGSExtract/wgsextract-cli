"""scripts/release_notes.py: per-change fragments replace the shared notes file (#1281)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.release_notes import main


def notes_dir(tmp_path: Path, fragments: dict[str, str]) -> Path:
    unreleased = tmp_path / "unreleased"
    unreleased.mkdir(parents=True)
    (unreleased / "README.md").write_text("# How to add notes\n", encoding="utf-8")
    for version in ("0.8.8", "0.8.9", "1.0.0"):
        (tmp_path / f"v{version}.md").write_text(
            f"# WGS Extract {version}\n", encoding="utf-8"
        )
    for name, text in fragments.items():
        (unreleased / name).write_text(text, encoding="utf-8")
    return tmp_path


def run(notes: Path, *args: str, changelog: Path | None = None) -> int:
    desktop = ["--gui-changelog", str(changelog)] if changelog else []
    return main(["--notes-dir", str(notes), *desktop, *args])


def desktop_notes(root: Path, fragments: dict[str, str]) -> Path:
    changelog = root / "gui" / "docs" / "CHANGELOG.md"
    unreleased = changelog.parent / "changelog" / "unreleased"
    unreleased.mkdir(parents=True)
    (unreleased / "README.md").write_text("# How to add app notes\n", encoding="utf-8")
    for name, text in fragments.items():
        (unreleased / name).write_text(text, encoding="utf-8")
    changelog.write_text(
        "# Changelog\n\n## [0.8.9] - 2026-11-21\n\n### Fixed\n- Old fix.\n",
        encoding="utf-8",
    )
    return changelog


def test_1537_assembly_publishes_app_notes_in_both_places(tmp_path: Path) -> None:
    notes = notes_dir(tmp_path / "cli", {"12-new.md": "## New\n\n- CLI feature.\n"})
    changelog = desktop_notes(
        tmp_path,
        {
            "10-fix.md": "## Fixed\n\n- App fix.\n",
            "9-fix.md": "## Fixed\n\n- Earlier app fix.\n",
            "14-added.md": "## Added\n\n- App feature.\n",
        },
    )
    old_history = changelog.read_text(encoding="utf-8").split("## [0.8.9]", 1)[1]

    assert run(notes, "assemble", "0.9.0", changelog=changelog) == 0

    history = changelog.read_text(encoding="utf-8")
    assert "## [0.9.0] - " in history
    assert history.endswith(f"## [0.8.9]{old_history}")
    assert "installer target to `v0.9.0`" in history
    assert "### Added\n- App feature." in history
    assert "### Fixed\n- Earlier app fix.\n- App fix." in history
    release = (notes / "v0.9.0.md").read_text(encoding="utf-8")
    assert "## New\n\n- CLI feature." in release
    assert "## Desktop app\n\n### Added\n\n- App feature." in release
    assert "### Fixed\n\n- Earlier app fix.\n- App fix." in release
    assert sorted(p.name for p in (notes / "unreleased").iterdir()) == ["README.md"]
    assert sorted(
        p.name for p in (changelog.parent / "changelog" / "unreleased").iterdir()
    ) == ["README.md"]


def test_1537_shared_app_changelog_entries_fail_before_assembly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = notes_dir(tmp_path / "cli", {"12-new.md": "## New\n\n- CLI feature.\n"})
    changelog = desktop_notes(tmp_path, {})
    text = changelog.read_text(encoding="utf-8").replace(
        "## [0.8.9]", "## Unreleased\n\n### Added\n- Shared edit.\n\n## [0.8.9]"
    )
    changelog.write_text(text, encoding="utf-8")

    assert run(notes, "check", changelog=changelog) == 1
    assert "shared Unreleased section" in capsys.readouterr().err
    assert run(notes, "assemble", "0.9.0", changelog=changelog) == 1
    assert changelog.read_text(encoding="utf-8") == text
    assert not (notes / "v0.9.0.md").exists()
    assert (notes / "unreleased" / "12-new.md").is_file()


def test_1537_failed_changelog_write_leaves_assembly_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = notes_dir(tmp_path / "cli", {})
    changelog = desktop_notes(tmp_path, {"10-fix.md": "## Fixed\n\n- App fix.\n"})
    before = changelog.read_bytes()
    replace = Path.replace

    def disk_error(source: Path, target: Path) -> Path:
        if target == changelog:
            raise PermissionError("changelog unavailable")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", disk_error)
        assert run(notes, "assemble", "0.9.0", changelog=changelog) == 1

    assert changelog.read_bytes() == before
    assert not (notes / "v0.9.0.md").exists()
    assert run(notes, "assemble", "0.9.0", changelog=changelog) == 0
    assert "- App fix." in changelog.read_text(encoding="utf-8")


def test_1281_assemble_groups_sections_and_orders_by_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = notes_dir(
        tmp_path,
        {
            "10-later-fix.md": "## Fixes\n\n- Later fix (#10).\n",
            "9-earlier-fix.md": "## Fixes\n\n- Earlier fix\n  wraps (#9).\n",
            "12-feature.md": "## New\n\n- Feature (#12).\n\n"
            "## Deprecated\n\n- `old` is deprecated (#12).\n",
            "11-behaviour.md": "## Changed\n\n- Changed default (#11).\n",
        },
    )

    assert run(notes, "assemble", "v0.9.0") == 0

    assert (notes / "v0.9.0.md").read_text(encoding="utf-8") == (
        "# WGS Extract 0.9.0\n\n"
        "## Changed\n\n- Changed default (#11).\n\n"
        "## New\n\n- Feature (#12).\n\n"
        "## Fixes\n\n- Earlier fix\n  wraps (#9).\n- Later fix (#10).\n\n"
        "## Deprecated\n\n- `old` is deprecated (#12).\n\n"
        "**Full changelog:** <https://github.com/WGSExtract/wgsextract-cli/"
        "compare/v0.8.9...v0.9.0>\n"
    )
    assert sorted(p.name for p in (notes / "unreleased").iterdir()) == ["README.md"]
    capsys.readouterr()
    # The next release starts empty and valid.
    assert run(notes, "check") == 0
    assert "0 release-note fragment(s)" in capsys.readouterr().out


def test_1281_check_accepts_fragments_without_changing_them(tmp_path: Path) -> None:
    fragment = "## Fixes\n\n- A fix (#1155).\n"
    notes = notes_dir(tmp_path, {"1155-missing-ystrs.md": fragment, ".DS_Store": ""})

    assert run(notes, "check") == 0
    assert run(notes, "check") == 0
    assert (notes / "unreleased" / "1155-missing-ystrs.md").read_text(
        encoding="utf-8"
    ) == fragment


@pytest.mark.parametrize(
    ("name", "text", "problem"),
    [
        ("missing-ystrs.md", "## Fixes\n\n- Fix.\n", "NUMBER-slug.md"),
        ("1155_missing.md", "## Fixes\n\n- Fix.\n", "NUMBER-slug.md"),
        ("1155-Missing.md", "## Fixes\n\n- Fix.\n", "NUMBER-slug.md"),
        ("1155-missing.txt", "## Fixes\n\n- Fix.\n", "NUMBER-slug.md"),
        ("1155-missing.md", "## Bugfixes\n\n- Fix.\n", "unknown section"),
        ("1155-missing.md", "- Fix.\n", "start with a ## section"),
        ("1155-missing.md", "## Fixes\n\n## New\n\n- Feature.\n", "list of `- `"),
        ("1155-missing.md", "## Fixes\n\n- A.\n\n## Fixes\n\n- B.\n", "duplicate"),
        ("1155-missing.md", "# WGS Extract\n\n## Fixes\n\n- Fix.\n", "title"),
        ("1155-missing.md", "## Fixes\n\n- Fix.\n\nStray text.\n", "list of `- `"),
        ("1155-missing.md", "## Fixes\n\n- Fix.\n### Detail\n", "list of `- `"),
    ],
)
def test_1281_check_rejects_bad_fragments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    text: str,
    problem: str,
) -> None:
    notes = notes_dir(tmp_path, {name: text})

    assert run(notes, "check") == 1
    assert problem in capsys.readouterr().err


def test_1281_shared_unreleased_file_is_rejected_and_nothing_assembled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = notes_dir(tmp_path, {"7-fix.md": "## Fixes\n\n- Fix.\n"})
    (notes / "unreleased.md").write_text(
        "## Fixes\n\n- Old shared entry.\n", encoding="utf-8"
    )

    assert run(notes, "check") == 1
    assert run(notes, "assemble", "0.9.0") == 1
    assert "unreleased.md" in capsys.readouterr().err
    assert not (notes / "v0.9.0.md").exists()
    assert (notes / "unreleased" / "7-fix.md").exists()


@pytest.mark.parametrize("version", ["0.8.9", "0.9", "next"])
def test_1281_assemble_refuses_existing_or_invalid_versions(
    tmp_path: Path, version: str
) -> None:
    notes = notes_dir(tmp_path, {"7-fix.md": "## Fixes\n\n- Fix.\n"})

    assert run(notes, "assemble", version) == 1
    assert (notes / "v0.8.9.md").read_text(encoding="utf-8") == "# WGS Extract 0.8.9\n"
    assert (notes / "unreleased" / "7-fix.md").exists()


def test_1281_check_fails_without_the_unreleased_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = notes_dir(tmp_path, {})
    (notes / "unreleased" / "README.md").unlink()
    (notes / "unreleased").rmdir()

    assert run(notes, "check") == 1
    assert "unreleased/README.md is missing" in capsys.readouterr().err


def test_1281_assemble_without_fragments_writes_nothing(tmp_path: Path) -> None:
    notes = notes_dir(tmp_path, {})

    assert run(notes, "assemble", "0.9.0") == 1
    assert not (notes / "v0.9.0.md").exists()


def git(repository: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            "-c",
            "core.hooksPath=" + os.devnull,
        ]
        + list(args),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """A checkout whose notes live in docs/release-notes, as in this repository."""
    root = tmp_path / "repo"
    notes = notes_dir(root / "docs" / "release-notes", {})
    (notes / "unreleased" / "7-fix.md").write_text(
        "## Fixes\n\n- Fix.\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text(
        '[project]\nversion = "0.8.9"\n', encoding="utf-8"
    )
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def test_1281_previous_release_comes_from_tags_not_notes_files(
    repository: Path,
) -> None:
    # v0.8.10 was released as a draft with generated notes, so it has no
    # notes file; v0.8.11.md exists, but its release never got tagged.
    git(repository, "tag", "v0.8.9")
    git(repository, "tag", "v0.8.10")
    notes = repository / "docs" / "release-notes"
    (notes / "v0.8.11.md").write_text("# WGS Extract 0.8.11\n", encoding="utf-8")

    assert run(notes, "assemble", "0.9.0") == 0
    assert "compare/v0.8.10...v0.9.0>" in (notes / "v0.9.0.md").read_text(
        encoding="utf-8"
    )


def test_1537_late_desktop_fragment_blocks_release(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = repository / "docs" / "release-notes"
    changelog = desktop_notes(repository, {})
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "desktop base")
    git(repository, "checkout", "-qb", "release-0.9.0")
    assert run(notes, "assemble", "0.9.0", changelog=changelog) == 0
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "release")
    late = changelog.parent / "changelog" / "unreleased" / "8-late.md"
    late.write_text("## Fixed\n\n- Late desktop fix.\n", encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "late desktop fragment")

    assert run(notes, "check", "--base", "main", changelog=changelog) == 1
    assert "0 CLI and 1 GUI" in capsys.readouterr().err


def test_1537_packaging_release_still_records_the_installer_version(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = repository / "docs" / "release-notes"
    changelog = desktop_notes(repository, {})
    (notes / "unreleased" / "7-fix.md").unlink()
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "empty fragments")
    git(repository, "checkout", "-qb", "release-0.9.0")
    (repository / "pyproject.toml").write_text(
        '[project]\nversion = "0.9.0"\n', encoding="utf-8"
    )
    git(repository, "commit", "-qam", "bump")

    assert run(notes, "check", "--base", "main", changelog=changelog) == 1
    assert "no dated entry for 0.9.0" in capsys.readouterr().err
    assert run(notes, "assemble", "0.9.0", changelog=changelog) == 0
    assert "installer target to `v0.9.0`" in changelog.read_text(encoding="utf-8")
    assert run(notes, "check", "--base", "main", changelog=changelog) == 0


def test_1281_fragment_landing_after_assembly_fails_the_release_check(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = repository / "docs" / "release-notes"
    git(repository, "checkout", "-qb", "release-0.9.0")
    assert run(notes, "assemble", "0.9.0") == 0
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "release")
    assert run(notes, "check", "--base", "main") == 0

    # Another PR's fragment merges cleanly into the release PR's queue commit.
    git(repository, "checkout", "-qb", "queue")
    (notes / "unreleased" / "8-late.md").write_text(
        "## New\n\n- Late.\n", encoding="utf-8"
    )
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "late fragment")
    capsys.readouterr()
    assert run(notes, "check", "--base", "main") == 1
    assert "v0.9.0.md is added here" in capsys.readouterr().err

    # Once the release lands, PRs add fragments for the next one.
    git(repository, "checkout", "-q", "main")
    git(repository, "merge", "-q", "--ff-only", "release-0.9.0")
    git(repository, "checkout", "-qb", "next")
    (notes / "unreleased" / "9-next.md").write_text(
        "## New\n\n- Next.\n", encoding="utf-8"
    )
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "next fragment")
    assert run(notes, "check", "--base", "main") == 0


def test_1281_version_bump_without_assembled_notes_fails_the_check(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # release.yml can publish a draft without a notes file; its fragments
    # would otherwise be announced again by the next release.
    notes = repository / "docs" / "release-notes"
    git(repository, "checkout", "-qb", "release-0.9.0")
    (repository / "pyproject.toml").write_text(
        '[project]\nversion = "0.9.0"\n', encoding="utf-8"
    )
    git(repository, "commit", "-qam", "bump")

    assert run(notes, "check", "--base", "main") == 1
    assert "version becomes 0.9.0" in capsys.readouterr().err


def test_1281_version_bump_is_read_from_toml_not_one_line_layout(
    repository: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = repository / "docs" / "release-notes"
    layout = '[tool.other]\nversion = "1.0"\n\n[project]\nversion = "{}"  # bump\n'
    (repository / "pyproject.toml").write_text(layout.format("0.8.9"), encoding="utf-8")
    git(repository, "commit", "-qam", "reformat")
    git(repository, "checkout", "-qb", "release-0.9.0")
    (repository / "pyproject.toml").write_text(layout.format("0.9.0"), encoding="utf-8")
    git(repository, "commit", "-qam", "bump")

    assert run(notes, "check", "--base", "main") == 1
    assert "version becomes 0.9.0" in capsys.readouterr().err


def test_github_body_pins_relative_links_without_changing_source(
    tmp_path: Path,
) -> None:
    notes = notes_dir(tmp_path / "docs" / "release-notes", {})
    for relative in (
        "docs/release-notes/v0.17.0.md",
        "docs/api.md",
        "docs/configuration.md",
        "native/deepvariant/README.md",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Guide\n", encoding="utf-8")
    source = notes / "v0.17.2.md"
    body = (
        "# WGS Extract 0.17.2\n\n"
        "[Earlier](v0.17.0.md) and [API](../api.md#commands).\n"
        "[Native](../../native/deepvariant/README.md).\n"
        '[Reference][guide]\n\n[guide]: ../configuration.md "Settings"\n'
        "[Web](https://wgse.bio/) [Section](#fixes) <https://wgse.bio/>\n"
        "`[Example](../example.md)`\n"
        "```markdown\n[Example](../example.md)\n```\n"
    )
    source.write_text(body, encoding="utf-8")
    output = tmp_path / "github-body.md"

    assert run(notes, "github-body", "v0.17.2", "--output", str(output)) == 0

    expected = (
        "# WGS Extract 0.17.2\n\n"
        "[Earlier](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/release-notes/v0.17.0.md) and "
        "[API](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/api.md#commands).\n"
        "[Native](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/native/deepvariant/README.md).\n"
        '[Reference][guide]\n\n[guide]: https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/configuration.md "Settings"\n'
        "[Web](https://wgse.bio/) [Section](#fixes) <https://wgse.bio/>\n"
        "`[Example](../example.md)`\n"
        "```markdown\n[Example](../example.md)\n```\n"
    )
    assert output.read_text(encoding="utf-8") == expected
    assert source.read_text(encoding="utf-8") == body


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '[Space](<../a guide.md#section> "Title")',
            '[Space](<https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/a%20guide.md#section> "Title")',
        ),
        (
            "[Brackets](../guide_(old).md)",
            "[Brackets](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/guide_(old).md)",
        ),
        (
            '[Nested](../guide_(older_(draft)).md "Title")',
            '[Nested](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/guide_(older_(draft)).md "Title")',
        ),
        (
            "<a href=\"../a 'guide'.md\">Guide</a> <img src='../a \"guide\".png'>",
            "<a href=\"https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/a%20'guide'.md\">Guide</a> "
            "<img src='https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/a%20%22guide%22.png'>",
        ),
        (
            "``[Example](../example.md) ` still code\\n[Example](../example.md)``",
            "``[Example](../example.md) ` still code\\n[Example](../example.md)``",
        ),
        (
            '<a href="/docs/api.md">API</a> ![Image](../image.png)',
            '<a href="https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/api.md">API</a> '
            "![Image](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/docs/image.png)",
        ),
        (
            "[Mail](mailto:help@example.com) [Site](//wgse.bio/)\n"
            "~~~markdown\n[Example](../example.md)\n~~~\n",
            "[Mail](mailto:help@example.com) [Site](//wgse.bio/)\n"
            "~~~markdown\n[Example](../example.md)\n~~~\n",
        ),
    ],
)
def test_github_body_preserves_markdown_link_syntax(body: str, expected: str) -> None:
    from scripts.release_notes import github_body

    assert github_body(body, "v0.17.2") == expected


def test_github_body_refuses_to_overwrite_relative_source(tmp_path: Path) -> None:
    notes = notes_dir(tmp_path, {})
    source = notes / "v0.17.2.md"
    body = "[Earlier](v0.17.0.md)\n"
    source.write_text(body, encoding="utf-8")

    assert run(notes, "github-body", "v0.17.2", "--output", str(source)) == 1
    assert source.read_text(encoding="utf-8") == body


def test_2885_assembly_rebases_fragment_links_before_publication(
    tmp_path: Path,
) -> None:
    notes = notes_dir(
        tmp_path / "docs" / "release-notes",
        {
            "2836-command-name-crosswalk.md": (
                "## Changed\n\n"
                "- [Crosswalk](../../command-name-changes.md#commands).\n"
                '  [Guide]: <../../a%20guide.md?view=full#commands> "Title"\n'
                '  <a href="/docs/command-name-changes.md">Crosswalk</a>\n'
                '  <a href="../../a guide.md">Guide</a>\n'
                "  <a href='../../a guide.md'>Guide</a>\n"
                "  ![Image](../../image.png) [Section](#changed)\n"
                "  [Web](https://wgse.bio/)\n"
            )
        },
    )
    for name in ("command-name-changes.md", "a guide.md", "image.png"):
        (tmp_path / "docs" / name).write_text("guide", encoding="utf-8")
    output = tmp_path / "github-body.md"

    assert run(notes, "assemble", "0.9.0") == 0
    assembled = (notes / "v0.9.0.md").read_text(encoding="utf-8")
    assert "[Crosswalk](../command-name-changes.md#commands)" in assembled
    assert '[Guide]: <../a%20guide.md?view=full#commands> "Title"' in assembled
    assert "![Image](../image.png)" in assembled
    assert '<a href="../a guide.md">Guide</a>' in assembled
    assert "<a href='../a guide.md'>Guide</a>" in assembled
    assert run(notes, "github-body", "v0.9.0", "--output", str(output)) == 0
    published = output.read_text(encoding="utf-8")
    assert "/blob/v0.9.0/docs/command-name-changes.md#commands" in published
    assert "/blob/v0.9.0/docs/a%20guide.md?view=full#commands" in published
    assert (
        '<a href="https://github.com/WGSExtract/wgsextract-cli/blob/v0.9.0/docs/a%20guide.md">Guide</a>'
        in published
    )
    assert (
        "<a href='https://github.com/WGSExtract/wgsextract-cli/blob/v0.9.0/docs/a%20guide.md'>Guide</a>"
        in published
    )
    assert "/blob/v0.9.0/docs/image.png" in published
    assert "[Section](#changed)" in published
    assert "[Web](https://wgse.bio/)" in published


@pytest.mark.parametrize(
    "entry",
    [
        "[Missing](../../missing.md#commands)",
        '[Missing]: ../../missing.md "Title"',
        "![Missing](../../missing.md)",
        '<a href="/missing.md">Missing</a>',
    ],
)
def test_2885_publication_rejects_missing_assembled_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], entry: str
) -> None:
    notes = notes_dir(
        tmp_path / "docs" / "release-notes",
        {"2885-missing.md": f"## Fixes\n\n- Missing target.\n  {entry}\n"},
    )
    output = tmp_path / "github-body.md"
    output.write_text("previous body", encoding="utf-8")

    assert run(notes, "assemble", "0.9.0") == 0
    assert run(notes, "github-body", "v0.9.0", "--output", str(output)) == 1
    error = capsys.readouterr().err
    assert "missing.md" in error
    assert "does not exist" in error
    assert output.read_text(encoding="utf-8") == "previous body"


@pytest.mark.parametrize("indent", ["  ", "    ", "\t"])
@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_2885_indented_fences_are_not_rebased_checked_or_published(
    tmp_path: Path, indent: str, fence: str
) -> None:
    example = (
        f"{indent}{fence}markdown\n"
        f"{indent}[Example](../../missing.md)\n"
        f'{indent}<a href="../../missing.md">Example</a>\n'
        f"{indent}{fence}\n"
    )
    notes = notes_dir(
        tmp_path / "docs" / "release-notes",
        {
            "2885-examples.md": "## Fixes\n\n- Examples:\n"
            + example
            + "- [Guide](../../guide.md).\n"
        },
    )
    (tmp_path / "docs" / "guide.md").write_text("guide", encoding="utf-8")
    output = tmp_path / "github-body.md"

    assert run(notes, "assemble", "0.9.0") == 0
    assembled = (notes / "v0.9.0.md").read_text(encoding="utf-8")
    assert example in assembled
    assert "[Guide](../guide.md)" in assembled
    assert run(notes, "github-body", "v0.9.0", "--output", str(output)) == 0
    published = output.read_text(encoding="utf-8")
    assert example in published
    assert "/blob/v0.9.0/docs/guide.md" in published


@pytest.mark.parametrize(
    ("opener", "inner", "closer"),
    [
        ("````markdown", "```text", "````"),
        ("~~~~markdown", "~~~text", "~~~~"),
        ("```markdown", "```text", "````"),
        ("~~~markdown", "~~~text", "~~~~"),
        ("```markdown", "~~~", "```"),
        ("~~~markdown", "```", "~~~"),
        ("````markdown", "```", ""),
    ],
)
def test_2885_fences_require_matching_marker_length_and_whitespace(
    tmp_path: Path, opener: str, inner: str, closer: str
) -> None:
    example = (
        f"  {opener}\n  {inner}\n  [Example](../../missing.md)\n  ```\n  {closer}\n"
    )
    notes = notes_dir(
        tmp_path / "docs" / "release-notes",
        {"2885-examples.md": "## Fixes\n\n- Example:\n" + example},
    )
    output = tmp_path / "github-body.md"

    assert run(notes, "assemble", "0.9.0") == 0
    assert example.rstrip() in (notes / "v0.9.0.md").read_text(encoding="utf-8")
    assert run(notes, "github-body", "v0.9.0", "--output", str(output)) == 0
    assert example.rstrip() in output.read_text(encoding="utf-8")


def test_2885_destination_escapes_and_references_are_decoded_before_targets(
    tmp_path: Path,
) -> None:
    """CommonMark backslash escapes and character references name the file
    they decode to, and the rewritten link still decodes to that file."""
    notes = notes_dir(
        tmp_path / "docs" / "release-notes",
        {
            "2885-escapes.md": (
                "## Fixes\n\n"
                "- [Old](../../guide_\\(old\\).md) [Open](../../open_\\(.md)\n"
                '  [Amp](../../a&amp;b.md) <a href="../../a&amp;b.md">Amp</a>\n'
                "  [Char](<../../a&#32;guide.md>)\n"
            )
        },
    )
    for name in ("guide_(old).md", "open_(.md", "a&b.md", "a guide.md"):
        (tmp_path / "docs" / name).write_text("guide", encoding="utf-8")
    output = tmp_path / "github-body.md"

    assert run(notes, "assemble", "0.9.0") == 0
    assembled = (notes / "v0.9.0.md").read_text(encoding="utf-8")
    assert "[Old](../guide_(old).md)" in assembled
    assert "[Open](../open_\\(.md)" in assembled
    assert "[Amp](../a&b.md)" in assembled
    assert '<a href="../a&amp;b.md">Amp</a>' in assembled
    assert "[Char](<../a guide.md>)" in assembled
    assert run(notes, "github-body", "v0.9.0", "--output", str(output)) == 0
    published = output.read_text(encoding="utf-8")
    base = "https://github.com/WGSExtract/wgsextract-cli/blob/v0.9.0/docs/"
    assert f"[Old]({base}guide_(old).md)" in published
    assert f"[Open]({base}open_\\(.md)" in published
    assert f"[Amp]({base}a&b.md)" in published
    assert f'<a href="{base}a&amp;b.md">Amp</a>' in published
    assert f"[Char](<{base}a%20guide.md>)" in published


def test_2885_current_unreleased_fragment_links_resolve_after_assembly(
    tmp_path: Path,
) -> None:
    from scripts.release_notes import GUI_CHANGELOG, NOTES, github_body

    notes = tmp_path / "docs" / "release-notes"
    shutil.copytree(NOTES, notes)
    changelog = tmp_path / "gui" / "docs" / "CHANGELOG.md"
    shutil.copytree(GUI_CHANGELOG.parent / "changelog", changelog.parent / "changelog")
    shutil.copyfile(GUI_CHANGELOG, changelog)

    assert run(notes, "assemble", "99.0.0", changelog=changelog) == 0
    assembled = (notes / "v99.0.0.md").read_text(encoding="utf-8")
    # Validate against the checked-out tree, not the copied fragments alone.
    github_body(assembled, "v99.0.0", notes=NOTES)


def test_2885_assembly_rebases_desktop_links_for_each_destination(
    tmp_path: Path,
) -> None:
    notes = notes_dir(tmp_path / "docs" / "release-notes", {})
    changelog = desktop_notes(
        tmp_path,
        {"2885-guide.md": "## Added\n\n- [Guide](../../guide.md).\n"},
    )
    (changelog.parent / "guide.md").write_text("guide", encoding="utf-8")
    output = tmp_path / "github-body.md"

    assert run(notes, "assemble", "0.9.0", changelog=changelog) == 0
    assembled = (notes / "v0.9.0.md").read_text(encoding="utf-8")
    assert "[Guide](../../gui/docs/guide.md)" in assembled
    assert "[Guide](guide.md)" in changelog.read_text(encoding="utf-8")
    assert run(notes, "github-body", "v0.9.0", "--output", str(output)) == 0
    assert "/blob/v0.9.0/gui/docs/guide.md" in output.read_text(encoding="utf-8")


def test_3155_query_only_link_targets_version_file(tmp_path):
    from scripts.release_notes import github_body

    notes = tmp_path / "docs/release-notes"
    notes.mkdir(parents=True)
    (notes / "v1.0.0.md").write_text("notes")
    assert github_body("[x](?plain=1)", "v1.0.0", notes=notes).endswith(
        "/docs/release-notes/v1.0.0.md?plain=1)"
    )
