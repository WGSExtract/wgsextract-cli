"""#1180: output contracts are checked against a pinned previous-release baseline."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from scripts import output_contract_baselines as baselines
from scripts import output_contract_surface as surface
from scripts import output_contracts as contracts
from scripts.output_contract_surface import Finding
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.test_trio_vcfs import _trio
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = "src/wgsextract_cli/assets/schemas"
RESULT = f"{SCHEMAS}/wgsextract.result.1.schema.json"


def _is_repository(path: Path) -> bool:
    """Whether ``path`` has its own repository. With a base temp folder inside
    this checkout, git would find the checkout's, whose release tags make each
    check regenerate every baseline."""
    return (path / ".git").exists()


def _serialize_baselines(
    result: tuple[dict[str, dict[str, Any]], list[Finding]],
) -> str:
    payload = {
        "baselines": result[0],
        "problems": [
            [f.level, f.code, f.document, f.path, f.release, f.message]
            for f in result[1]
        ],
    }
    return json.dumps(payload, separators=(",", ":"))


def _deserialize_baselines(
    text: str,
) -> tuple[dict[str, dict[str, Any]], list[Finding]]:
    payload = json.loads(text)
    return payload["baselines"], [Finding(*row) for row in payload["problems"]]


def _read_cached_baselines_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        _deserialize_baselines(text)
        return text
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_cached_baselines_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


@pytest.fixture(scope="module", autouse=True)
def _cache_pure_contract_work(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Memoize pure schema flattening, immutable checkout baselines, and
    non-git temp-repo baseline loads within this test session only, always
    returning freshly deserialized independent copies to each caller."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "output-contracts")
    orig_flatten = baselines.flatten
    orig_effective = baselines.effective_baselines
    orig_git = baselines.git
    flatten_cache: dict[str, str] = {}
    root_baselines_cache: list[str] = []
    nongit_baselines_cache: dict[tuple[tuple[str, bytes], ...], str] = {}

    def cached_flatten(schema: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        key = json.dumps(schema, sort_keys=True, separators=(",", ":"))
        cached = flatten_cache.get(key)
        if cached is None:
            cached = json.dumps(orig_flatten(schema), separators=(",", ":"))
            flatten_cache[key] = cached
        return json.loads(cached)

    def cached_effective(
        root: Path, base: str | None
    ) -> tuple[dict[str, dict[str, Any]], list[Finding]]:
        if base is None and root == ROOT:
            if not root_baselines_cache:
                disk = cache_dir / "root-effective.json"
                text = _read_cached_baselines_text(disk)
                if text is None:
                    text = _serialize_baselines(orig_effective(root, None))
                    _write_cached_baselines_text(disk, text)
                root_baselines_cache.append(text)
            return _deserialize_baselines(root_baselines_cache[0])
        if base is None and not _is_repository(root):
            key = tuple(baselines.worktree_baselines(root).items())
            text = nongit_baselines_cache.get(key)
            if text is None:
                digest = hashlib.sha256(
                    b"\0".join(name.encode() + b"\0" + data for name, data in key)
                ).hexdigest()[:16]
                disk = cache_dir / f"nongit-{digest}.json"
                text = _read_cached_baselines_text(disk)
                if text is None:
                    text = _serialize_baselines(orig_effective(root, None))
                    _write_cached_baselines_text(disk, text)
                nongit_baselines_cache[key] = text
            return _deserialize_baselines(text)
        return orig_effective(root, base)

    def fast_git(root: Path, *args: str) -> bytes | None:
        if root != ROOT and not _is_repository(root):
            return None
        return orig_git(root, *args)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(baselines, "flatten", cached_flatten)
        mp.setattr(baselines, "effective_baselines", cached_effective)
        mp.setattr(contracts, "effective_baselines", cached_effective)
        mp.setattr(baselines, "git", fast_git)
        yield


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The contract inputs of this checkout: registry, baselines, schemas,
    release notes and the producer sources scanned for output roles."""
    root = tmp_path_factory.mktemp("contracts")
    shutil.copytree(ROOT / "contracts", root / "contracts")
    shutil.copytree(ROOT / "docs/release-notes", root / "docs/release-notes")
    shutil.copytree(
        ROOT / "src/wgsextract_cli",
        root / "src/wgsextract_cli",
        ignore=lambda folder, names: [
            name
            for name in names
            if name == "__pycache__"
            or (
                not name.endswith(".py")
                and not (Path(folder) / name).is_dir()
                and not folder.endswith("schemas")
            )
        ],
    )
    return root


@pytest.fixture
def repo(template: Path, tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(template / "contracts", root / "contracts")
    shutil.copytree(template / "docs", root / "docs")
    src_dst = root / "src/wgsextract_cli"
    if os.name == "nt":
        shutil.copytree(template / "src/wgsextract_cli", src_dst)
        return root
    src_dst.mkdir(parents=True)
    for child in (template / "src/wgsextract_cli").iterdir():
        if child.name == "assets":
            shutil.copytree(child, src_dst / "assets")
        else:
            (src_dst / child.name).symlink_to(child, target_is_directory=child.is_dir())
    return root


def edit(root: Path, path: str, change: Callable[[dict[str, Any]], object]) -> None:
    file = root / path
    document = json.loads(file.read_text(encoding="utf-8"))
    change(document)
    file.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def errors(found: list[Finding]) -> dict[str, Finding]:
    return {f"{f.code} {f.key()}": f for f in found if f.level == "error"}


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def commit_all(root: Path, message: str) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


def drop_exit_code(schema: dict[str, Any]) -> None:
    del schema["properties"]["exit_code"]
    schema["required"].remove("exit_code")


def latest_pinned_release(root: Path) -> str:
    pinned, problems = baselines.effective_baselines(root, None)
    latest = baselines.newest(pinned)
    assert not errors(problems) and latest is not None
    return str(latest["release"])


def test_1180_checkout_matches_the_latest_pinned_baseline() -> None:
    assert not errors(contracts.check(ROOT))


def test_1180_dropping_a_stable_field_from_producer_and_schema_still_fails(
    repo: Path, tmp_path: Path
) -> None:
    """The gap #1180 closes: a field removed from both the writer and its
    schema passes the current contract but not the previous release's."""
    library = tmp_path / "library"
    result = api.ref.list(api.RefListParams(ref=library)).to_dict()
    edit(repo, RESULT, drop_exit_code)
    result.pop("exit_code")
    schema = json.loads((repo / RESULT).read_text(encoding="utf-8"))
    jsonschema.validate(result, schema)  # The current-only check is satisfied.

    found = errors(contracts.check(repo))

    removed = found["stable_field_removed wgsextract.result/1:exit_code"]
    assert removed.release == latest_pinned_release(repo)
    assert "breaking-change procedure" in removed.message
    assert contracts.main(["--root", str(repo), "check"]) == 1


def test_1180_an_owner_approved_break_is_reported_and_must_stay_current(
    repo: Path,
) -> None:
    approval = {
        "document": "wgsextract.result/1",
        "path": "exit_code",
        "code": "stable_field_removed",
        "approval": "#1180",
        "reason": "Test of the documented procedure.",
    }
    edit(repo, baselines.REGISTRY, lambda r: r["approved_breaks"].append(approval))
    assert "stale_approved_break wgsextract.result/1:exit_code" in errors(
        contracts.check(repo)
    )

    edit(repo, RESULT, drop_exit_code)
    edit(
        repo,
        baselines.REGISTRY,
        lambda r: r["documents"]["wgsextract.result/1"]["fields"].pop("exit_code"),
    )
    found = contracts.check(repo)
    assert not errors(found)
    assert any(f.level == "approved" and f.path == "exit_code" for f in found)

    edit(
        repo,
        baselines.REGISTRY,
        lambda r: r["approved_breaks"][0].update(approval="looks fine"),
    )
    assert "approved_break_invalid wgsextract.result/1:exit_code" in errors(
        contracts.check(repo)
    )


def test_1180_type_requiredness_values_and_tier_regressions_are_named(
    repo: Path,
) -> None:
    def regress(schema: dict[str, Any]) -> None:
        schema["properties"]["exit_code"] = {"type": "string"}
        schema["required"].remove("manifest")
        schema["properties"]["status"]["enum"].append("skipped")

    edit(repo, RESULT, regress)
    edit(
        repo,
        baselines.REGISTRY,
        lambda registry: registry["documents"]["wgsextract.result/1"]["fields"][
            "command"
        ].update(tier="experimental"),
    )

    found = errors(contracts.check(repo))

    assert {
        "stable_type_changed wgsextract.result/1:exit_code",
        "stable_requiredness_changed wgsextract.result/1:manifest",
        "stable_values_widened wgsextract.result/1:status",
        "stable_tier_downgraded wgsextract.result/1:command",
    } <= set(found)
    assert (
        "now also string"
        in found["stable_type_changed wgsextract.result/1:exit_code"].message
    )


def test_1180_changed_stable_meaning_is_incompatible(repo: Path) -> None:
    edit(
        repo,
        baselines.REGISTRY,
        lambda registry: registry["documents"]["wgsextract.result/1"]["fields"][
            "inputs[].fingerprint"
        ].update(meaning="A full-file SHA-256 integrity digest."),
    )
    found = errors(contracts.check(repo))
    assert "stable_meaning_changed wgsextract.result/1:inputs[].fingerprint" in found


def test_1180_additive_output_fields_are_permitted(repo: Path) -> None:
    def add(schema: dict[str, Any]) -> None:
        schema["properties"]["runtime"] = {"type": "string"}
        schema["$defs"]["file"]["properties"]["checksum"] = {"type": "string"}

    edit(repo, RESULT, add)
    found = contracts.check(repo)
    assert not errors(found)
    added = {f.key() for f in found if f.code == "field_added"}
    assert {
        "wgsextract.result/1:runtime",
        "wgsextract.result/1:outputs[].checksum",
    } <= added


def test_1448_experimental_change_hints_point_to_release_note_fragments(
    repo: Path,
) -> None:
    edit(
        repo,
        f"{SCHEMAS}/wgsextract.report.1.schema.json",
        lambda schema: schema["required"].remove("guide"),
    )
    edit(repo, baselines.REGISTRY, lambda registry: registry["roles"].pop("aadr"))

    found = errors(contracts.check(repo))

    for key in (
        "experimental_requiredness_changed wgsextract.report/1:guide",
        "experimental_role_removed roles:aadr",
    ):
        assert "docs/release-notes/unreleased/" in found[key].message
        assert "unreleased.md" not in found[key].message


def test_1180_experimental_changes_need_a_release_note_notice(repo: Path) -> None:
    edit(
        repo,
        f"{SCHEMAS}/wgsextract.report.1.schema.json",
        lambda schema: (
            schema["properties"].pop("guide"),
            schema["required"].remove("guide"),
        ),
    )
    assert "experimental_field_removed wgsextract.report/1:guide" in errors(
        contracts.check(repo)
    )

    # A mention in the baseline release's own notes is history, not a notice.
    baseline_notes = repo / "docs/release-notes" / f"{latest_pinned_release(repo)}.md"
    with baseline_notes.open("a", encoding="utf-8") as old:
        old.write("\n- `wgsextract.report/1:guide` changed.\n")
    assert "experimental_field_removed wgsextract.report/1:guide" in errors(
        contracts.check(repo)
    )
    (repo / "docs/release-notes/unreleased/1180-report-guide.md").write_text(
        "## Changed\n\n- The report's `wgsextract.report/1:guide` field is gone.\n",
        encoding="utf-8",
    )
    found_after = contracts.check(repo)
    assert not errors(found_after)
    assert any(
        f.level == "notice" and f.key() == "wgsextract.report/1:guide"
        for f in found_after
    )


def test_1180_internal_outputs_change_freely_but_declare_consumers(
    repo: Path,
) -> None:
    steps = f"{SCHEMAS}/wgsextract.steps.1.schema.json"
    edit(repo, steps, lambda schema: schema.update(properties={}, required=[]))
    assert not [f for f in contracts.check(repo) if f.document == "wgsextract.steps/1"]

    edit(
        repo,
        baselines.REGISTRY,
        lambda registry: registry["documents"]["wgsextract.steps/1"].pop("consumers"),
    )
    assert "internal_consumers_undeclared wgsextract.steps/1:" in errors(
        contracts.check(repo)
    )


def test_1180_an_unvalidated_scientific_result_cannot_be_stable(repo: Path) -> None:
    def promote(registry: dict[str, Any]) -> None:
        registry["documents"]["wgsextract.report/1"]["fields"]["sections"].update(
            tier="stable"
        )

    edit(repo, baselines.REGISTRY, promote)
    found = errors(contracts.check(repo))
    assert any(key.startswith("unvalidated_scientific_result ") for key in found)

    (repo / "docs/validation.md").write_text("Concordance study.\n", encoding="utf-8")
    edit(
        repo,
        baselines.REGISTRY,
        lambda registry: registry["documents"]["wgsextract.report/1"]["fields"][
            "sections"
        ].update(validation="docs/validation.md"),
    )
    assert not any(
        key.startswith("unvalidated_scientific_result ")
        for key in errors(contracts.check(repo))
    )


def test_1180_stable_output_roles_are_kept_and_name_their_producers(repo: Path) -> None:
    def change(registry: dict[str, Any]) -> None:
        del registry["roles"]["mt_bam"]
        registry["roles"]["phantom_report"] = {"tier": "stable", "meaning": "x"}

    edit(repo, baselines.REGISTRY, change)
    found = errors(contracts.check(repo))
    assert "stable_role_removed roles:mt_bam" in found
    assert "stable_role_without_producer roles:phantom_report" in found


def test_1180_dropping_a_stable_string_length_bound_is_a_widening(repo: Path) -> None:
    """Review of #1365: minLength was dropped, so an empty `command` passed."""
    edit(repo, RESULT, lambda schema: schema["properties"]["command"].pop("minLength"))
    found = errors(contracts.check(repo))
    assert (
        "minLength" in found["stable_type_changed wgsextract.result/1:command"].message
    )


def test_array_min_items_and_unique_items_compatibility() -> None:
    """Raising minItems or adding uniqueItems narrows; lowering or removing widens."""

    def array_surface(prop: dict[str, Any]) -> dict[str, dict[str, Any]]:
        schema = {
            "type": "object",
            "properties": {"ids": prop},
            "required": ["ids"],
        }
        return surface.classify(surface.flatten(schema), "stable", {})

    base = array_surface(
        {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "uniqueItems": True,
        }
    )
    assert base["ids"]["minItems"] == 2
    assert base["ids"]["uniqueItems"] is True

    narrower = array_surface(
        {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "uniqueItems": True,
        }
    )
    assert not errors(list(surface.compare("doc/1", narrower, base, "v0.14.0")))

    unconstrained = array_surface({"type": "array", "items": {"type": "string"}})
    assert "minItems" not in unconstrained["ids"]
    assert "uniqueItems" not in unconstrained["ids"]
    # Adding minItems and uniqueItems narrows an unconstrained baseline.
    assert not errors(list(surface.compare("doc/1", base, unconstrained, "v0.14.0")))

    # Lowering minItems or dropping uniqueItems widens a constrained baseline.
    lowered = array_surface(
        {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "uniqueItems": False,
        }
    )
    found = errors(list(surface.compare("doc/1", lowered, base, "v0.14.0")))
    message = found["stable_type_changed doc/1:ids"].message
    assert "minItems 1 (was 2)" in message
    assert "uniqueItems False (was True)" in message

    dropped = errors(list(surface.compare("doc/1", unconstrained, base, "v0.14.0")))
    dropped_message = dropped["stable_type_changed doc/1:ids"].message
    assert "minItems 0 (was 2)" in dropped_message
    assert "uniqueItems False (was True)" in dropped_message

    # anyOf merges to the weakest array constraint; null preserves array bounds.
    merged = array_surface(
        {
            "anyOf": [
                {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "uniqueItems": True,
                },
                {"type": "array", "items": {"type": "string"}, "minItems": 1},
            ]
        }
    )
    assert merged["ids"]["minItems"] == 1
    assert "uniqueItems" not in merged["ids"]

    nullable = array_surface(
        {
            "anyOf": [
                {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "uniqueItems": True,
                },
                {"type": "null"},
            ]
        }
    )
    assert nullable["ids"]["minItems"] == 1
    assert nullable["ids"]["uniqueItems"] is True


def test_array_min_items_and_unique_items_instance_checks() -> None:
    node = {"types": ["array"], "minItems": 2, "uniqueItems": True}
    assert surface.outside(node, ["a"])
    assert surface.outside(node, ["a", "a"])
    assert surface.outside(node, [1, 1.0])
    assert surface.outside(node, [{"id": 1}, {"id": 1}])
    assert not surface.outside(node, ["a", "b"])
    assert not surface.outside(node, [1, True])


def test_2320_array_const_and_enum_alternatives_weaken_array_bounds() -> None:
    """Array-valued const/enum alternatives must participate in the weakest
    minItems/uniqueItems merge so explicitly allowed arrays are not rejected."""
    constrained = {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 2,
        "uniqueItems": True,
    }

    def array_surface(prop: dict[str, Any]) -> dict[str, dict[str, Any]]:
        schema = {
            "type": "object",
            "properties": {"ids": prop},
            "required": ["ids"],
        }
        return surface.classify(surface.flatten(schema), "stable", {})

    base = array_surface(constrained)

    short_const = array_surface({"anyOf": [constrained, {"const": ["a"]}]})
    assert not surface.outside(short_const["ids"], ["a"])
    assert "minItems" not in short_const["ids"]
    assert "uniqueItems" not in short_const["ids"]
    widened = errors(list(surface.compare("doc/1", short_const, base, "v0.14.0")))
    widened_message = widened["stable_type_changed doc/1:ids"].message
    assert "minItems 0 (was 2)" in widened_message
    assert "uniqueItems False (was True)" in widened_message

    duplicate_const = array_surface({"anyOf": [constrained, {"const": ["a", "a"]}]})
    assert "minItems" not in duplicate_const["ids"]
    assert "uniqueItems" not in duplicate_const["ids"]
    assert not surface.outside(duplicate_const["ids"], ["a", "a"])

    const_first = array_surface({"anyOf": [{"const": ["a"]}, constrained]})
    assert "minItems" not in const_first["ids"]
    assert "uniqueItems" not in const_first["ids"]
    assert not surface.outside(const_first["ids"], ["a"])

    array_enum = array_surface({"anyOf": [constrained, {"enum": [["a"], ["b", "b"]]}]})
    assert "minItems" not in array_enum["ids"]
    assert "uniqueItems" not in array_enum["ids"]
    assert not surface.outside(array_enum["ids"], ["a"])
    assert not surface.outside(array_enum["ids"], ["b", "b"])

    mixed_enum = array_surface({"anyOf": [constrained, {"enum": [None, ["a"]]}]})
    assert "minItems" not in mixed_enum["ids"]
    assert "uniqueItems" not in mixed_enum["ids"]
    assert not surface.outside(mixed_enum["ids"], ["a"])
    assert not surface.outside(mixed_enum["ids"], None)

    non_array_const = array_surface({"anyOf": [constrained, {"const": None}]})
    assert non_array_const["ids"]["minItems"] == 2
    assert non_array_const["ids"]["uniqueItems"] is True
    assert surface.outside(non_array_const["ids"], ["a"])
    assert surface.outside(non_array_const["ids"], ["a", "a"])
    assert not surface.outside(non_array_const["ids"], None)


def test_1180_an_unrestricted_object_alternative_widens_its_children(
    repo: Path,
) -> None:
    """Review of #1365: `error: {}` became valid while `error.kind` stayed
    required in the surface, so the widening passed."""
    edit(
        repo,
        RESULT,
        lambda schema: schema["properties"]["error"]["anyOf"].append(
            {"type": "object"}
        ),
    )
    found = errors(contracts.check(repo))
    assert {
        "stable_requiredness_changed wgsextract.result/1:error.kind",
        "stable_type_changed wgsextract.result/1:error.kind",
    } <= set(found)


def test_1180_removing_a_document_with_stable_fields_is_a_stable_break(
    repo: Path,
) -> None:
    """Review of #1365: an experimental document's stable `schema` and
    `generated` fields vanished behind a mere release-note notice."""
    edit(repo, baselines.REGISTRY, lambda r: r["documents"].pop("wgsextract.report/1"))
    (repo / "docs/release-notes/unreleased/1180-report-document.md").write_text(
        "## Removed\n\n- `wgsextract.report/1:` is gone.\n", encoding="utf-8"
    )
    assert "stable_document_removed wgsextract.report/1:" in errors(
        contracts.check(repo)
    )


def test_1180_sample_folder_overrides_are_not_checked_as_file_overrides() -> None:
    """Review of #1365: `override.sex` was also read as an `override.*` entry."""
    folder_wide = {"schema": "wgsextract.sample/1", "override": {"sex": "Female"}}
    assert contracts.check_output(ROOT, folder_wide) == []
    unknown = {"schema": "wgsextract.sample/1", "override": {"sex": "Unknown"}}
    assert set(errors(contracts.check_output(ROOT, unknown))) == {
        "stable_type_mismatch_in_output wgsextract.sample/1:override.sex"
    }


def test_1180_editing_the_baseline_in_the_same_change_cannot_erase_the_comparison(
    repo: Path,
) -> None:
    git(repo, "init", "-q")
    filename = f"{latest_pinned_release(repo)}.json"
    base = commit_all(repo, "base")
    edit(repo, RESULT, drop_exit_code)

    def forge(baseline: dict[str, Any]) -> None:
        del baseline["documents"]["wgsextract.result/1"]["paths"]["exit_code"]
        baseline["digest"] = baselines.digest(baseline)

    edit(repo, f"contracts/baselines/{filename}", forge)
    commit_all(repo, "drop exit_code and its baseline row")

    found = errors(contracts.check(repo, base))

    assert f"baseline_modified baselines:{filename}" in found
    assert "stable_field_removed wgsextract.result/1:exit_code" in found
    assert contracts.main(["--root", str(repo), "check", "--base", base]) == 1

    # Nor can the same change approve its own baseline edit.
    approval = {
        "document": "baselines",
        "path": filename,
        "code": "baseline_modified",
        "approval": "#1180",
        "reason": "Self-approval.",
    }
    edit(repo, baselines.REGISTRY, lambda r: r["approved_breaks"].append(approval))
    found = errors(contracts.check(repo, base))
    assert {
        f"baseline_modified baselines:{filename}",
        f"approved_break_invalid baselines:{filename}",
    } <= set(found)


def test_1180_baselines_are_pinned_from_a_release_tag_and_stay_immutable(
    repo: Path,
) -> None:
    git(repo, "init", "-q")
    commit = commit_all(repo, "release")
    git(repo, "tag", "v9.9.8")
    target = baselines.pin(repo, "v9.9.8")
    pinned = json.loads(target.read_text(encoding="utf-8"))
    assert (pinned["release"], pinned["commit"]) == ("v9.9.8", commit)
    assert pinned["tiers_source"] == "release"
    assert pinned["digest"] == baselines.digest(pinned)
    assert not errors(contracts.check(repo))
    with pytest.raises(SystemExit, match="immutable"):
        baselines.pin(repo, "v9.9.8")

    def forge(baseline: dict[str, Any]) -> None:
        del baseline["documents"]["wgsextract.result/1"]["paths"]["status"]
        baseline["digest"] = baselines.digest(baseline)

    edit(repo, "contracts/baselines/v9.9.8.json", forge)
    assert "baseline_unverified baselines:v9.9.8.json" in errors(contracts.check(repo))

    base = commit_all(repo, "forged")
    shutil.copy(
        repo / "contracts/baselines/v9.9.8.json",
        repo / "contracts/baselines/v9.9.9.json",
    )
    edit(
        repo,
        "contracts/baselines/v9.9.9.json",
        lambda b: (b.update(release="v9.9.9"), b.update(digest=baselines.digest(b))),
    )
    # No v9.9.9 tag exists, so a PR cannot add a newer baseline of its own.
    assert "baseline_unverified baselines:v9.9.9.json" in errors(
        contracts.check(repo, base)
    )


def test_1180_a_later_release_cannot_bootstrap_its_own_tiers(repo: Path) -> None:
    """Review of #1365: a `bootstrap` baseline of a tag that has a registry
    skipped the tag's tiers, so an empty one could become the newest."""
    git(repo, "init", "-q")
    commit = commit_all(repo, "release")
    git(repo, "tag", "v9.9.8")
    forged = json.loads(
        (repo / "contracts/baselines/v0.8.9.json").read_text(encoding="utf-8")
    )
    forged.update(release="v9.9.8", commit=commit, documents={}, roles={})
    forged["digest"] = baselines.digest(forged)
    (repo / "contracts/baselines/v9.9.8.json").write_text(
        json.dumps(forged), encoding="utf-8"
    )
    found = errors(contracts.check(repo, commit))
    assert "bootstrap" in found["baseline_unverified baselines:v9.9.8.json"].message


@needs_htslib
@pytest.mark.usefixtures("reuse_tool_versions")
def test_1180_real_outputs_of_every_stable_role_producer_meet_the_baseline(
    tmp_path: Path,
) -> None:
    sam = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:1000",
        "@SQ\tSN:chrM\tLN:16569",
        "r1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII",
        "rM\t0\tchrM\t1\t60\t4M\t*\t0\t0\tACGT\tIIII",
    ]
    bam = Path(sam_to_bam(sam, tmp_path / "fake.bam"))
    from_api = api.reads.extract(
        api.ReadsExtractParams(
            region="mt", input=bam, outdir=tmp_path / "api", threads=1
        )
    ).to_dict()
    rc, stdout, stderr = run_cli_in_process(
        [
            "reads",
            "extract",
            "--region",
            "mt",
            "--input",
            str(bam),
            "--outdir",
            str(tmp_path / "cli"),
        ]
        + ["--threads", "1", "--card", "--json"]
    )
    assert rc == 0, stderr
    from_cli = json.loads(stdout)
    manifest = json.loads(Path(from_cli["manifest"]).read_text(encoding="utf-8"))
    child, mother, father = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    trio = api.vcf.trio(
        api.VcfTrioParams(
            proband=Path(child),
            mother=Path(mother),
            father=Path(father),
            outdir=tmp_path / "trio",
        )
    ).to_dict()
    rc, stdout, stderr = run_cli_in_process(
        ["vcf", "filter", "--vcf-input", child, "--expr", "QUAL>30"]
        + ["--outdir", str(tmp_path / "filter"), "--json"]
    )
    assert rc == 0, stderr
    filtered = json.loads(stdout)

    documents: tuple[dict[str, Any], ...] = (
        from_api,
        from_cli,
        manifest,
        trio,
        filtered,
    )
    for document in documents:
        assert contracts.check_output(ROOT, document) == []
    recorded = {
        record["role"]
        for document in documents
        for key in ("inputs", "outputs")
        for record in document[key]
    }
    registry = json.loads((ROOT / baselines.REGISTRY).read_text(encoding="utf-8"))
    stable = {r for r, e in registry["roles"].items() if e["tier"] == "stable"}
    assert stable <= recorded, "each stable role needs a representative real run here"

    regressed = json.loads(json.dumps(manifest))
    del regressed["outputs"][0]["fingerprint"]
    regressed["outputs"] = [
        o for o in regressed["outputs"] if o["role"] != "result_card"
    ]
    regressed["exit_code"] = 256
    regressed["provenance"]["started"] = "yesterday"
    found = errors(contracts.check_output(ROOT, regressed))
    assert {
        "stable_field_missing_in_output wgsextract.result/1:outputs[].fingerprint",
        "stable_role_missing_in_output wgsextract.result/1:result_card",
        "stable_type_mismatch_in_output wgsextract.result/1:exit_code",
        "stable_type_mismatch_in_output wgsextract.result/1:provenance.started",
    } <= set(found)


def test_3157_remote_input_preserves_pinned_fingerprint_contract():
    from tests.http_server import serving
    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import CommandResult

    with serving(b"alignment") as server:
        record = FileRecord.describe(server.url_for("sample.bam"), "input")
    run = CommandResult(command="inspect", inputs=[record])
    run.finalize(probe_tools=False)
    result = run.to_dict()
    pinned, problems = baselines.effective_baselines(ROOT, None)
    latest = baselines.newest(pinned)
    assert latest is not None and not errors(problems)
    assert not errors(
        surface.check_instance("wgsextract.result/1", result, latest, latest["release"])
    )
    assert result["inputs"][0]["fingerprint"] is None
    assert result["inputs"][0]["remote_identity"].startswith("url:")


def test_3155_missing_baseline_release_is_excluded(tmp_path):
    folder = tmp_path / baselines.BASELINES
    folder.mkdir(parents=True)
    (folder / "v1.0.0.json").write_text(json.dumps({"documents": {}, "digest": "bad"}))
    valid, findings = baselines.effective_baselines(tmp_path, None)
    assert any(f.code == "baseline_invalid" for f in findings)
    assert baselines.newest(valid) is None


def test_3155_union_branches_keep_reference_context():
    target = {"type": "object", "properties": {"v": {"type": "string"}}}
    branches = [
        {"$ref": "#/$defs/T"},
        {"type": "object", "properties": {"c": {"$ref": "#/$defs/T"}}},
    ]

    def schema(options):
        return {
            "$defs": {"T": target},
            "type": "object",
            "properties": {"r": {"anyOf": options}},
        }

    first = surface.flatten(schema(branches))
    assert "r.c.v" in first
    assert first == surface.flatten(schema(list(reversed(branches))))


@pytest.mark.parametrize(
    "bounded,literal,key",
    [
        ({"type": "string", "minLength": 3}, "x", "minLength"),
        ({"type": "number", "minimum": 3}, 1, "minimum"),
        ({"type": "number", "maximum": 3}, 5, "maximum"),
        ({"type": "string", "pattern": "^aaa"}, "x", "pattern"),
    ],
)
def test_3155_literals_weaken_union_bounds(bounded, literal, key):
    record = surface.describe([bounded, {"const": literal}], True)
    assert not surface.outside(record, literal)
    assert surface._narrower(record, surface.describe([bounded], True))


@pytest.mark.parametrize("root", ["anyOf", "$ref"])
def test_3155_root_applicators_are_traversed(root):
    obj = {"type": "object", "properties": {"stable": {"type": "string"}}}
    schema = (
        {"anyOf": [obj]}
        if root == "anyOf"
        else {"$defs": {"T": obj}, "$ref": "#/$defs/T"}
    )
    assert "stable" in surface.flatten(schema)


def test_3155_enum_uses_json_value_equality():
    node = {"types": ["object"], "values": ['{"a": 1, "b": 2}']}
    assert not surface.outside(node, {"b": 2, "a": 1.0})
    assert surface.outside(node, {"a": True, "b": 2})
    assert not surface._narrower({**node, "values": ['{"b": 2, "a": 1.0}']}, node)


def test_3155_specific_scientific_evidence_wins(tmp_path):
    (tmp_path / "valid.md").write_text("validated")
    fields = {
        "parent": {"validation": "missing.md"},
        "parent.child": {"validation": "valid.md"},
    }
    registry = {"documents": {"doc": {"tier": "stable", "fields": fields}}}
    paths = {
        name: {"tier": "stable", "scientific": name.endswith("child")}
        for name in fields
    }
    findings = contracts.validate_registry(
        tmp_path, registry, {"doc": {"paths": paths}}
    )
    assert not any(f.code == "unvalidated_scientific_result" for f in findings)


def test_3155_invalid_approval_cannot_settle():
    finding = Finding(
        "error", "stable_field_removed", "doc", "field", "v1.0.0", "removed"
    )
    entry = {"document": "doc", "path": "field", "code": finding.code, "reason": "test"}
    settled = contracts.settle([finding], [entry], "")
    assert settled[0] == finding


def test_3155_integer_enum_accepts_equivalent_float_not_boolean():
    node = {"types": ["integer"], "values": ["1"]}
    assert not surface.outside(node, 1.0)
    assert surface.outside(node, True)
    assert surface.outside(node, 1.5)


def test_3155_ordinary_integer_fields_remain_strict():
    paths = {"exit_code": {"types": ["integer"], "required": True, "tier": "stable"}}
    baseline = {"documents": {"doc": {"paths": paths}}}
    findings = surface.check_instance("doc", {"exit_code": 1.0}, baseline, "v1.0.0")
    assert [item.code for item in findings] == ["stable_type_mismatch_in_output"]
    assert surface.check_instance("doc", {"exit_code": 1}, baseline, "v1.0.0") == []


@pytest.mark.parametrize(
    "bounded,literal,bad",
    [
        ({"type": "number", "minimum": 3}, 5, 1),
        ({"type": "number", "maximum": 3}, 1, 5),
        ({"type": "string", "minLength": 3}, "long", "x"),
        ({"type": "string", "pattern": "^aaa"}, "aaaa", "x"),
        ({"type": "string", "format": "date-time"}, "2026-01-01T00:00:00Z", "x"),
    ],
)
@pytest.mark.parametrize("keyword", ["const", "enum"])
def test_3155_satisfying_literals_preserve_bounds(bounded, literal, bad, keyword):
    alternative = {keyword: literal if keyword == "const" else [literal]}
    record = surface.describe([bounded, alternative], True)
    assert surface.outside(record, bad)
    assert not surface.outside(record, literal)
    assert not surface._narrower(record, surface.describe([bounded], True))
    assert surface._narrower(
        surface.describe([{"type": bounded["type"]}], True), record
    )


@pytest.mark.parametrize("literal", [5, "long"])
def test_3155_finite_only_domains_keep_pinned_representation(literal):
    assert surface.describe([{"const": literal}], True) == {
        "types": ["integer" if isinstance(literal, int) else "string"],
        "required": True,
        "values": [json.dumps(literal)],
    }
