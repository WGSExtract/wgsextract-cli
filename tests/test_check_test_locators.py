"""Regression coverage for the static GUI test-locator guard."""

from __future__ import annotations

from typing import TYPE_CHECKING

from scripts.check_test_locators import ROOT, find_stale_locators, literal_locators

if TYPE_CHECKING:
    from pathlib import Path


def _write(root: Path, relative: str, contents: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def test_2452_merged_catalogue_rejects_retired_locator(tmp_path: Path) -> None:
    builtin = "gui/resources/BuiltinStrings/strings.en.toml"
    old_catalog = '"next.jobs.startOver" = "Run again offline"\n'
    new_catalog = '"next.jobs.startOver" = "Run again"\n'
    _write(tmp_path, builtin, old_catalog)
    _write(tmp_path, "gui/examples/WGSExtract/strings/strings.en.toml", "")
    new_test = "gui/next/tests/jobs/resume.browser.mjs"
    stale_locator = 'page.getByRole("button", { name: "Run again offline" }).click();\n'

    # #2420 added a test on the old catalogue; #2428 updated the catalogue
    # but didn't have the new test on its head. Both heads passed separately.
    _write(tmp_path, new_test, stale_locator)
    assert not find_stale_locators(tmp_path)
    (tmp_path / new_test).unlink()
    _write(tmp_path, builtin, new_catalog)
    assert not find_stale_locators(tmp_path)

    _write(tmp_path, new_test, stale_locator)
    assert find_stale_locators(tmp_path) == [
        f"{new_test}:1: getByRole('Run again offline'): no English substring match",
    ]
    _write(
        tmp_path,
        new_test,
        'page.getByRole("button", { name: "Run again", exact: true }).click();\n',
    )
    assert not find_stale_locators(tmp_path)


def test_find_stale_locators_matches_english_values_not_keys_or_comments(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "gui/resources/BuiltinStrings/strings.en.toml",
        '"next.jobs.startOver" = "Run again"\n'
        '"next.jobs.removeSaved" = "Remove %{count} saved files"\n'
        '"next.jobs.fixtureText" = "%{text}"\n',
    )
    _write(
        tmp_path,
        "gui/examples/WGSExtract/strings/strings.en.toml",
        '"classic.confirm" = "Show details"\n',
    )
    _write(
        tmp_path,
        "gui/next/src/Job.svelte",
        '<!-- <button>Old action</button> --><button aria-label="Open drawer">Contents</button>',
    )
    _write(tmp_path, "gui/app/web/index.html", "<input placeholder='Folder'>")
    classic_test = "gui/app/tests/classic.test.ts"
    _write(
        tmp_path,
        classic_test,
        'page.getByText("Show details", { exact: true });\n'
        'page.getByText("run AGAIN");\n'
        'page.getByLabel("Remove 2 saved files", { exact: true });\n'
        'page.getByText("Contents", { exact: true });\n'
        'page.getByLabel("Open drawer", { exact: true });\n'
        'page.getByText("Run", { exact: true });\n'
        'page.getByText("run again", { exact: true });\n'
        'page.getByText("next.jobs.startOver");\n'
        'page.getByText("Old action");\n'
        'page.getByPlaceholder("Folder", { exact: true });\n'
        'page.getByRole("button", { name: "  Run  \\t a\\u00adgain ", exact: true });\n',
    )
    assert find_stale_locators(tmp_path) == [
        f"{classic_test}:6: getByText('Run'): no English exact match",
        f"{classic_test}:7: getByText('run again'): no English exact match",
        f"{classic_test}:8: getByText('next.jobs.startOver'): no English substring match",
        f"{classic_test}:9: getByText('Old action'): no English substring match",
    ]


def test_literal_locators_handles_multiline_options_and_dynamic_arguments() -> None:
    source = r"""
// page.getByText("ignored comment");
const snippet = 'page.getByText("ignored example")';
page.getByRole(
  role,
  { exact: true, nested: { name: "not the name" }, "name": "Open, please" },
);
page.getByText('It\'s ready', { exact: true });
page.getByLabel(`Use the folder`);
page.getByPlaceholder("Path\u2026", { exact: false });
page.getByText(file.name);
page.getByText(`Open ${file.name}`);
page.getByText("Open " + file.name);
page.getByRole("button", { name: /ready [(,}]/i });
page.getByText(/ignore [})]/);
page.getByText("Example.cram"); // locator-guard: dynamic — fixture filename
page.getByRole("link", {
  name: "Example person", // locator-guard: dynamic — fixture person
});
page.getByText("// locator-guard: dynamic is not a comment");
page.getByRole("region", { name: "History" }).getByText("test.log"); // locator-guard: dynamic — fixture log
page.getByText("unexplained"); // locator-guard: dynamic
"""
    assert list(literal_locators(source)) == [
        (6, "getByRole", "Open, please", True),
        (8, "getByText", "It's ready", True),
        (9, "getByLabel", "Use the folder", False),
        (10, "getByPlaceholder", "Path…", False),
        (20, "getByText", "// locator-guard: dynamic is not a comment", False),
        (21, "getByRole", "History", False),
        (22, "getByText", "unexplained", False),
    ]


def test_repository_gui_locators_match_current_english() -> None:
    findings = find_stale_locators(ROOT)
    assert not findings, (
        "Update stale locators; mark test data with // locator-guard: dynamic and a reason:\n"
        + "\n".join(findings)
    )
