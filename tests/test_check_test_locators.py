"""Regression coverage for the static GUI test-locator guard."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_test_locators import (
    ROOT,
    TEST_DIRS,
    find_stale_locators,
    literal_locators,
)
from scripts.ci_changes import routes
from scripts.ci_select_tests import ci_policy_tests, ci_test_targets, select_tests
from scripts.ci_test_dependencies import docs_test_targets

CI_POLICY = True
REPOSITORY_GUARD = True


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


def test_file_scope_only_reports_selected_gui_tests(tmp_path: Path) -> None:
    _write(tmp_path, "gui/resources/BuiltinStrings/strings.en.toml", 'open = "Open"\n')
    _write(tmp_path, "gui/examples/WGSExtract/strings/strings.en.toml", "")
    selected = "gui/next/tests/selected.mjs"
    other = "gui/app/tests/other.mjs"
    stale = 'page.getByText("Retired text");\n'
    _write(tmp_path, selected, stale)
    _write(tmp_path, other, stale)

    assert find_stale_locators(tmp_path, files=[Path(selected)]) == [
        f"{selected}:1: getByText('Retired text'): no English substring match"
    ]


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


def test_find_stale_locators_matches_substrings_of_rendered_templates(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "gui/resources/BuiltinStrings/strings.en.toml",
        'remove = "Remove %{count} saved files"\n'
        'budget = "%{size} budgeted for running jobs"\n'
        'fixture = "%{text}"\n',
    )
    _write(
        tmp_path,
        "gui/examples/WGSExtract/strings/strings.en.toml",
        'workspace = "Current {{usersWorkspace}}"\n',
    )
    test_path = "gui/next/tests/jobs.browser.mjs"
    _write(
        tmp_path,
        test_path,
        'page.getByText("2 saved files");\n'
        'page.getByText("2 saved files", { exact: true });\n'
        'page.getByText("move 2 SAVED file");\n'
        'page.getByText("1 GB budgeted", { exact: false });\n'
        'page.getByText("Remove 2 saved files", { exact: true });\n'
        'page.getByText("2");\n'
        'page.getByText("%{count}");\n'
        'page.getByText("Current workspace", { exact: true });\n'
        'page.getByText("{{usersWorkspace}}");\n',
    )
    assert find_stale_locators(tmp_path) == [
        f"{test_path}:2: getByText('2 saved files'): no English exact match",
        f"{test_path}:6: getByText('2'): no English substring match",
        f"{test_path}:7: getByText('%{{count}}'): no English substring match",
        f"{test_path}:9: getByText('{{{{usersWorkspace}}}}'): no English substring match",
    ]


def test_find_stale_locators_matches_dotted_classic_placeholder(tmp_path: Path) -> None:
    _write(tmp_path, "gui/resources/BuiltinStrings/strings.en.toml", "")
    _write(
        tmp_path,
        "gui/examples/WGSExtract/strings/strings.en.toml",
        'remove = "Remove {{row.title}} and delete its outputs?"\n',
    )
    test_path = "gui/app/tests/classic.test.ts"
    _write(
        tmp_path,
        test_path,
        'page.getByText("Remove Example and delete its outputs?", { exact: true });\n'
        'page.getByText("row.title");\n',
    )
    assert find_stale_locators(tmp_path) == [
        f"{test_path}:2: getByText('row.title'): no English substring match",
    ]


def test_find_stale_locators_does_not_infer_prose_or_composed_labels(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "gui/resources/BuiltinStrings/strings.en.toml",
        'open = "Open %{name}"\n'
        'viewer = "Open %{name} in genome viewer"\n'
        'microarray = "%{count} microarray"\n'
        'disk = "%{free} free · %{budget} budgeted"\n',
    )
    _write(tmp_path, "gui/examples/WGSExtract/strings/strings.en.toml", "")
    test_path = "gui/next/tests/home.browser.mjs"
    _write(
        tmp_path,
        test_path,
        'page.getByText("Open Reports folder", { exact: true });\n'
        'page.getByText("Open the retired dialog");\n'
        'page.getByText("Open the retired dialog", { exact: true });\n'
        'page.getByText("2 CRAM · 1 microarray");\n'
        'page.getByText("2 CRAM · 1 microarray", { exact: true });\n'
        'page.getByText("2 GB free · 1 GB budgeted", { exact: true });\n'
        'page.getByText("free · 1 GB budgeted");\n',
    )
    assert find_stale_locators(tmp_path) == [
        f"{test_path}:2: getByText('Open the retired dialog'): no English substring match",
        f"{test_path}:3: getByText('Open the retired dialog'): no English exact match",
        f"{test_path}:4: getByText('2 CRAM · 1 microarray'): no English substring match",
        f"{test_path}:5: getByText('2 CRAM · 1 microarray'): no English exact match",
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


def test_literal_locators_skips_comments_before_option_values() -> None:
    source = """\
page.getByRole("button", { name: /* reason */ "Run again offline" });
page.getByRole("button", { name: "Run again", exact: /* reason */ true });
page.getByRole("button", { name: // reason
  "Run again" });
"""
    assert list(literal_locators(source)) == [
        (1, "getByRole", "Run again offline", False),
        (2, "getByRole", "Run again", True),
        (4, "getByRole", "Run again", False),
    ]


@pytest.mark.parametrize(
    "source",
    [
        'page.getByRole("button", { name: /.getByText("ignored regex")/i });',
        'const pattern = () => /.getByText("ignored regex")/i;',
    ],
)
def test_literal_locators_ignores_locator_text_inside_regex(source: str) -> None:
    assert not list(literal_locators(source))


@pytest.mark.parametrize(
    "source",
    [
        'const action = () => /"/.test(value) && page.getByText("Run again offline");',
        'function action() { return /* reason */ /"/.test(value) && page.getByText("Run again offline"); }',
        'const action = value / /"/.test(other) && page.getByText("Run again offline");',
    ],
)
def test_literal_locators_finds_locator_after_regex_with_quote(source: str) -> None:
    assert list(literal_locators(source)) == [
        (1, "getByText", "Run again offline", False),
    ]


@pytest.mark.parametrize(
    "head",
    [
        "if (ready)",
        "if (check(ready))",
        "while (ready)",
        "for (; ready;)",
        "for await (const value of values)",
        "with (scope)",
    ],
)
def test_literal_locators_finds_locator_after_unary_not_at_statement_head(
    head: str,
) -> None:
    source = f'{head} !/"/.test(s) && page.getByText("Old label");'
    assert list(literal_locators(source, typescript=True)) == [
        (1, "getByText", "Old label", False),
    ]


@pytest.mark.parametrize("trivia", ["\n", "\r\n", "/*\n comment */", "// comment\n"])
def test_literal_locators_finds_locator_after_unary_not_on_next_line(
    trivia: str,
) -> None:
    source = (
        f'const ready = check(){trivia}!/"/.test(s) && page.getByText("Old label");'
    )
    assert list(literal_locators(source, typescript=True)) == [
        (2, "getByText", "Old label", False),
    ]


@pytest.mark.parametrize("operand", ["value", "obj.if(ready)", "(value)"])
def test_literal_locators_preserves_division_after_non_null_assertion(
    operand: str,
) -> None:
    source = (
        f'const ratio = {operand} /* comment */ ! / page.getByText("Old label") / 2;'
    )
    assert list(literal_locators(source, typescript=True)) == [
        (1, "getByText", "Old label", False),
    ]


@pytest.mark.parametrize("numerator", ["value", "value++", "obj.return"])
def test_literal_locators_does_not_swallow_division_operands(numerator: str) -> None:
    source = f'const ratio = {numerator} / page.getByText("Run again offline") / 2;'
    assert list(literal_locators(source)) == [
        (1, "getByText", "Run again offline", False),
    ]


@pytest.mark.parametrize(
    "expression",
    [
        'width as Pixels<"screen"> / (await page.getByText("Old label").count()) / 2',
        'width satisfies Outer<Inner<number>> /* divisor */ / page.getByText("Old label").count() / 2',
        'a > /"/.test(s) && width as Pixels<"screen"> / page.getByText("Old label").count() / 2',
        'width as Pixels<"screen"> / /"/.test(s) && page.getByText("Old label")',
        'width! as schema.Pixels<{ unit: Unit<"screen"> }> / page.getByText("Old label").count() / 2',
    ],
)
def test_find_stale_locators_after_typescript_generic_closer(
    tmp_path: Path, expression: str
) -> None:
    _write(tmp_path, "gui/resources/BuiltinStrings/strings.en.toml", "")
    _write(tmp_path, "gui/examples/WGSExtract/strings/strings.en.toml", "")
    test_path = "gui/next/tests/width.test.ts"
    _write(tmp_path, test_path, f"const result = {expression};\n")
    assert find_stale_locators(tmp_path) == [
        f"{test_path}:1: getByText('Old label'): no English substring match",
    ]


@pytest.mark.parametrize(
    "source",
    [
        'count > /.getByText("ignored regex")/i.test(s);',
        'const result: Flag<T> = low < count > /.getByText("ignored regex")/i.test(s);',
        'const f = (a: Flag<T> = low < count > /.getByText("ignored regex")/i.test(s)) => a;',
        'const result = { ok: low < count > /.getByText("ignored regex")/i.test(s) };',
        'const result = a as Flag<T> && low < count > /.getByText("ignored regex")/i.test(s);',
        'const result = yes ? a as Flag<T> : low < count > /.getByText("ignored regex")/i.test(s);',
        'const result = a as Flag<T> ? low < count > /.getByText("ignored regex")/i.test(s) : no;',
        'const a = value as Flag<T>\nlow < count > /.getByText("ignored regex")/i.test(s);',
        'const result = satisfies < count > /.getByText("ignored regex")/i.test(s);',
    ],
)
def test_literal_locators_ignores_regex_after_greater_than_comparison(
    source: str,
) -> None:
    assert not list(literal_locators(source, typescript=True))


def test_literal_locators_finds_locator_after_greater_than_comparison() -> None:
    source = 'const result = a > /x/.test(s) && page.getByText("Old label");'
    assert list(literal_locators(source, typescript=True)) == [
        (1, "getByText", "Old label", False),
    ]


@pytest.mark.parametrize(
    "type_prefix",
    [
        "const value:",
        "const fn = (value?:",
        "function fn(value:",
        "class Child extends",
        "class Child implements",
        "class Child implements Other,",
        "type Alias =",
    ],
)
def test_token_matches_treats_type_argument_closer_as_operand(type_prefix: str) -> None:
    from scripts.check_test_locators import _token_matches

    # The slash pair distinguishes division tokens from a regex without
    # needing a syntactically complete declaration in each context.
    source = f"{type_prefix} Outer<Inner<T>> / divisor / 2"
    assert [match[0] for match in _token_matches(source, typescript=True)][-5:] == [
        ">",
        "/",
        "divisor",
        "/",
        "2",
    ]


def test_token_matches_scans_repeated_comparisons_once() -> None:
    from scripts.check_test_locators import _token_matches

    source = "a > /x/.test(s);\n" * 1_000
    matches = list(_token_matches(source, typescript=True))
    assert len(matches) == 9_000
    assert sum(match.lastgroup == "regex" for match in matches) == 1_000


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("gui/next/tests/jobs.browser.mjs", {"docs"}),
        # The Learn site also renders the English catalogue (#2871).
        ("gui/resources/BuiltinStrings/strings.en.toml", {"docs", "site"}),
    ],
)
def test_2452_gui_locator_guard_runs_in_required_docs_lane(
    path: str, expected: set[str]
) -> None:
    guard = "tests/test_check_test_locators.py"
    assert guard in select_tests([path])
    assert guard in docs_test_targets([path])
    assert {area for area, enabled in routes([path]).items() if enabled} == expected


def test_2452_locator_guard_script_change_runs_in_ci_policy() -> None:
    paths = ["scripts/check_test_locators.py"]
    guard = "tests/test_check_test_locators.py"
    assert guard in ci_policy_tests()
    assert guard in ci_test_targets(paths)
    assert not routes(paths)["cli"]


def test_repository_gui_locators_match_current_english() -> None:
    for folder in TEST_DIRS:
        assert (ROOT / folder).is_dir(), (
            f"Update the locator guard's test directory: {folder}"
        )
    findings = find_stale_locators(ROOT)
    assert not findings, (
        "Update stale locators; mark test data with // locator-guard: dynamic and a reason:\n"
        + "\n".join(findings)
    )


@pytest.mark.parametrize("head", ["if (x)", "while (x)", "for (;x;)"])
def test_regex_after_statement_head_is_not_a_locator(head):
    from scripts.check_test_locators import literal_locators

    source = (
        head
        + ' /a.getByText("NoSuchTranslationXYZ")/.test(y); a.getByText("Real violation");'
    )
    found = list(literal_locators(source, typescript=False))
    assert [item[2] for item in found] == ["Real violation"]
