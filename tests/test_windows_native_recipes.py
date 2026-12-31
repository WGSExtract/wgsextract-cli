"""Regression coverage for Windows native tool recipe wiring."""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest
import yaml

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
# A dotted name, or a full or selected value loaded from another file.
_EXPRESSION = re.compile(
    r"""\$\{\{\s*(?:(?:load_from_file\("(?P<file>[^"]+)"\))(?P<keys>(?:\.\w+)*)|(?P<names>\w+(?:\.\w+)*))\s*\}\}"""
)


@pytest.mark.parametrize(
    "directory",
    [
        "windows/recipes/samtools",
        "windows/recipes/bcftools",
        "windows/recipes/htslib",
        "windows/recipes/bwa-mem3",
        "windows-arm64/recipes/samtools",
        "windows-arm64/recipes/bcftools",
        "windows-arm64/recipes/htslib",
        "windows-arm64/recipes/bwa-mem3",
        "glimpse2",
    ],
)
def test_3005_cram_path_patch_is_applied_to_each_windows_htslib(directory):
    recipe = PACKAGING / directory / "recipe.yaml"
    source = yaml.safe_load(recipe.read_text(encoding="utf-8"))["source"]
    sources = source if isinstance(source, list) else [source]
    patches = [
        (recipe.parent / patch).resolve()
        for item in sources
        for patch in item.get("patches", [])
        if patch.endswith("-cram-reference-paths.patch")
    ]
    assert len(patches) == 1, f"{directory} must patch its own HTSlib copy"
    target = ""
    if recipe.parent.name in {"samtools", "bcftools"}:
        _, (version, _) = _recipe_build(recipe)
        target = f"htslib-{version}/"
    assert f"+++ b/{target}cram/cram_io.c" in patches[0].read_text(encoding="utf-8")


def test_3001_glimpse_recipe_installs_path_aware_executables():
    directory = PACKAGING / "glimpse2"
    recipe = yaml.safe_load((directory / "recipe.yaml").read_text(encoding="utf-8"))
    script = (directory / "build.sh").read_text(encoding="utf-8")
    assert 'install_path_aware_exe "$tool/bin/GLIMPSE2_$tool.exe"' in script
    assert any(dep.split()[0] == "python" for dep in recipe["requirements"]["build"])
    assert not any(
        dep.split()[0] == "python" for dep in recipe["requirements"].get("run", [])
    )


def _recipe_build(recipe: Path) -> tuple[str, list[str]]:
    """The name of ``recipe``'s package, then its version and build string."""
    data = yaml.safe_load(recipe.read_text(encoding="utf-8"))
    context: dict[str, Any] = {"build_number": data["build"]["number"]}

    def value(match: re.Match[str]) -> Any:
        found: Any = context
        if file := match["file"]:
            found = yaml.safe_load((recipe.parent / file).read_text(encoding="utf-8"))
        if names := match["keys"] or match["names"]:
            for name in names.lstrip(".").split("."):
                found = found[name]
        return found

    def render(template: str) -> Any:
        if whole := _EXPRESSION.fullmatch(template):
            return value(whole)
        text = _EXPRESSION.sub(lambda match: str(value(match)), template)
        assert "${{" not in text, f"{recipe} uses an unsupported expression"
        return text

    for name, template in data.get("context", {}).items():
        context[name] = render(template)
    package = data["package"]
    return package["name"], [
        render(package["version"]),
        render(data["build"]["string"]),
    ]


def _arm64_recipe_builds(packaging: Path) -> dict[str, list[str]]:
    recipes = packaging.glob("windows-arm64/recipes/*/recipe.yaml")
    return dict(map(_recipe_build, recipes))


def _arm64_candidate_pins() -> dict[str, list[str]]:
    pins = PACKAGING / "windows-arm64" / "candidate-pins.json"
    found: dict[str, list[str]] = json.loads(pins.read_text(encoding="utf-8"))
    return found


def test_windows_arm64_candidate_pins_match_the_recipe_builds() -> None:
    assert _arm64_candidate_pins() == _arm64_recipe_builds(PACKAGING)


@pytest.mark.parametrize(
    ("file", "old", "new", "changed"),
    [
        (
            "windows/upstream.yaml",
            'hts_125:\n  version: "',
            'hts_125:\n  version: "9.',
            {"bcftools", "htslib", "samtools"},
        ),
        (
            "windows-arm64/recipes/curl/recipe.yaml",
            'version: "',
            'version: "9.',
            {"curl"},
        ),
        (
            "windows-arm64/recipes/htslib/recipe.yaml",
            "string: wgse_arm64_",
            "string: wgse_arm64_neon_",
            {"htslib"},
        ),
    ],
    ids=["shared-version", "own-version", "build-string"],
)
def test_windows_arm64_pins_notice_version_or_build_string_drift(
    tmp_path: Path, file: str, old: str, new: str, changed: set[str]
) -> None:
    recipes = PACKAGING.glob("windows-arm64/recipes/*/recipe.yaml")
    for source in (PACKAGING / "windows" / "upstream.yaml", *recipes):
        copy = tmp_path / source.relative_to(PACKAGING)
        copy.parent.mkdir(parents=True, exist_ok=True)
        text = source.read_text(encoding="utf-8")
        if copy == tmp_path / file:
            assert text.count(old) == 1
            text = text.replace(old, new)
        copy.write_text(text, encoding="utf-8")
    builds, pins = _arm64_recipe_builds(tmp_path), _arm64_candidate_pins()
    assert builds.keys() == pins.keys()
    assert {name for name in pins if pins[name] != builds[name]} == changed


MEM2_PATH_SOURCES = {
    "src/FMI_search.h",
    "src/FMI_search.cpp",
    "src/bntseq.cpp",
    "src/fastmap.cpp",
}


@pytest.mark.parametrize(
    ("package", "sources"),
    [
        ("windows/recipes/bwa-mem2", MEM2_PATH_SOURCES),
        ("windows-arm64/recipes/bwa-mem2", MEM2_PATH_SOURCES),
        ("windows/recipes/bwa", {"bntseq.c", "bwase.c", "bwape.c"}),
        ("windows/recipes/wgse-bwa", {"bntseq.c", "bwase.c", "bwape.c"}),
        ("windows-arm64/recipes/bwa", {"bntseq.c", "bwase.c", "bwape.c"}),
        ("wgse-bwa", {"bntseq.c", "bwase.c", "bwape.c"}),
    ],
)
def test_2993_3000_3058_aligner_index_paths_have_no_fixed_buffers(package, sources):
    recipe = PACKAGING / package / "recipe.yaml"
    source = yaml.safe_load(recipe.read_text(encoding="utf-8"))["source"]
    patches = [
        (recipe.parent / patch).resolve()
        for item in (source if isinstance(source, list) else [source])
        for patch in [*item.get("patches", []), item.get("path", "")]
        if patch.endswith("-length-sized-index-paths.patch")
    ]
    assert len(patches) == 1, f"{package} must size index paths from their length"
    text = patches[0].read_text(encoding="utf-8")
    assert sources <= set(re.findall(r"^\+\+\+ b/(\S+)", text, re.M))


@pytest.mark.parametrize("package", ["bwa", "bwa-mem2"])
def test_3058_arm64_aligner_packages_pass_the_path_gate(package):
    build = PACKAGING / "windows-arm64/recipes" / package / "build.ps1"
    script = build.read_text(encoding="utf-8")
    assert "native_paths.py" in script
    if package == "bwa-mem2":
        # This recipe applies its index patches itself, in this order.
        assert re.search(r"0002-index64\S+ \"0003-length-sized-index-paths\"", script)


def test_3178_mem2_build_only_probe_matches_dispatcher_predicate():
    recipe = PACKAGING / "windows/recipes/bwa-mem2"
    probe = (recipe / "cpu_probe.c").read_text(encoding="utf-8")
    dispatcher = (recipe / "runsimd_win.c").read_text(encoding="utf-8")
    for predicate in ("__builtin_cpu_init();", '__builtin_cpu_supports("avx512bw")'):
        assert predicate in probe
        assert predicate in dispatcher
    build = (recipe / "build.sh").read_text(encoding="utf-8")
    assert build.index("/cpu_probe.c") < build.index("for isa in")
    assert '/.wgse/bwa-mem2-cpu-probe.exe"' in build
    shared = (recipe.parent / "env.sh").read_text(encoding="utf-8")
    assert 'cpu_probe=(--cpu-probe "$SRC_DIR/.wgse/bwa-mem2-cpu-probe.exe")' in shared
    assert '"${cpu_probe[@]}"' in shared


def test_3178_mem2_retains_original_receipt_after_dispatcher_qualification():
    recipe = PACKAGING / "windows/recipes/bwa-mem2"
    script = (recipe / "build.sh").read_text(encoding="utf-8")
    receipt = "bwa-mem2.avx512bw.json"
    copy = (
        f'install -D -m 644 "$(cygpath -u "$SRC_DIR")/out/native-paths/{receipt}" '
        f'\\\n    "$cache_root/native-paths/{receipt}"'
    )
    dispatcher = "install_path_aware_exe bwa-mem2.exe"
    assert copy in script
    assert dispatcher in script
    assert script.index(copy) > script.index(dispatcher)
    shared = (recipe.parent / "env.sh").read_text(encoding="utf-8")
    assert '--result "$SRC_DIR/out/native-paths/' in shared


def test_3178_windows_tools_retains_only_current_full_build_receipt():
    workflow = yaml.safe_load(
        (PACKAGING.parent / ".github/workflows/windows_tools.yml").read_text(
            encoding="utf-8"
        )
    )
    job = workflow["jobs"]["build"]
    assert job["if"] == "${{ github.event.pull_request.draft != true }}"
    build = next(
        step for step in job["steps"] if step.get("name") == "Build the packages"
    )
    upload = next(
        step
        for step in job["steps"]
        if step.get("with", {}).get("name") == "windows-tools"
    )
    # A compiler-cache hit must still run qualification; MEM3-only runs must not.
    assert build["if"] == upload["if"] == "!inputs.bwa_mem3_only"
    script = build["run"]
    receipt = "bwa-mem2.avx512bw.json"
    assert upload["with"]["path"].splitlines() == [
        "out/conda/win-64/*.conda",
        "!out/conda/win-64/wgse-bwa-mem3-*.conda",
        "out/conda/win-64/msys2-packages-used.txt",
        f"out/conda/win-64/{receipt}",
    ]
    assert upload["with"]["if-no-files-found"] == "error"
    build_command = "pixi exec --spec rattler-build"
    cleanup = "Remove-Item -LiteralPath $receipt -ErrorAction Stop"
    build_failure = "if ($LASTEXITCODE) { throw"
    copy = f"Copy-Item out/native-paths/{receipt} out/conda/win-64/ -ErrorAction Stop"
    receipt_paths = [
        f'"{directory}/{receipt}"'
        for directory in ("out/native-paths", "out/conda/win-64")
    ]
    for statement in (build_command, cleanup, build_failure, copy, *receipt_paths):
        assert statement in script
    for path in receipt_paths:
        assert script.index(path) < script.index(cleanup) < script.index(build_command)
    assert (
        script.index(build_command) < script.index(build_failure) < script.index(copy)
    )
    assert "--skip-existing" not in script


def test_3178_compiler_cache_does_not_restore_qualification_receipts():
    action = yaml.safe_load(
        (PACKAGING.parent / ".github/actions/compiler-cache/action.yml").read_text(
            encoding="utf-8"
        )
    )
    restore = next(
        step
        for step in action["runs"]["steps"]
        if step.get("uses", "").startswith("actions/cache/restore@")
    )
    assert restore["with"]["path"] == "out/compiler-cache"


def test_3178_windows_tools_receipt_is_not_a_release_asset():
    root = PACKAGING.parent
    workflow = yaml.safe_load(
        (root / ".github/workflows/windows_tools.yml").read_text(encoding="utf-8")
    )
    publish = next(
        step
        for step in workflow["jobs"]["publish"]["steps"]
        if step.get("uses") == "./.github/actions/publish-native-release"
    )["with"]
    action = yaml.safe_load(
        (root / ".github/actions/publish-native-release/action.yml").read_text(
            encoding="utf-8"
        )
    )
    assets = publish.get("assets", action["inputs"]["assets"]["default"])
    assert publish["extra-assets"] == "msys2-packages-used.txt"
    assert not any(
        fnmatchcase("bwa-mem2.avx512bw.json", pattern)
        for pattern in (assets + " " + publish["extra-assets"]).split()
    )


def test_3058_wgse_bwa_source_builds_apply_the_path_patch_and_gate():
    root = PACKAGING.parent
    cmake = (root / "native/bwa/CMakeLists.txt").read_text(encoding="utf-8")
    assert "0003-length-sized-index-paths.patch" in cmake
    for script in ("packaging/wgse-bwa/build.sh", "scripts/macos-build/aligners.sh"):
        assert "native_paths.py" in (root / script).read_text(encoding="utf-8")


def test_3248_macos_mem2_applies_path_fix_and_runs_native_gate():
    root = PACKAGING.parent
    cmake = (root / "native/bwa-mem2/CMakeLists.txt").read_text(encoding="utf-8")
    assert "find_package(Python3 3.10 REQUIRED COMPONENTS Interpreter)" in cmake
    assert 'bwa_mem2_index_paths COMMAND "${Python3_EXECUTABLE}"' in cmake
    assert "index_paths.patch" in cmake
    assert "add_test(NAME bwa_mem2_index_paths" in cmake
    assert "packaging/windows/native_paths.py" in cmake
    script = (root / "scripts/macos-build/aligners.sh").read_text(encoding="utf-8")
    assert 'if [[ "$tool" == wgse-bwa || "$tool" == wgse-bwa-mem2 ]]; then' in script


def test_3073_mem3_path_gate_rejects_missing_or_changed_index_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(PACKAGING / "windows" / "tests"))
    from mem3_records import check_index_paths

    short = tmp_path / "short" / "ref.fa"
    long = tmp_path / "référence-日本" / "ref.fa"
    for ref in (short, long):
        ref.parent.mkdir()
        for suffix in (".amb", ".ann", ".pac", ".bwt.2bit.64"):
            ref.with_name(ref.name + suffix).write_bytes(suffix.encode())

    check_index_paths(short, long)

    index = long.with_name(long.name + ".bwt.2bit.64")
    index.write_bytes(b"changed")
    with pytest.raises(AssertionError, match="Different .* index bytes"):
        check_index_paths(short, long)

    index.rename(tmp_path / index.name)
    with pytest.raises(AssertionError, match="Missing .* sidecar beside"):
        check_index_paths(short, long)


def test_3073_mem3_reference_start_gate_accepts_a_unicode_command_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(PACKAGING / "windows" / "tests"))
    from mem3_records import ascii_records

    record = "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"
    sam = f"@PG\tID:bwa-mem3\tCL:bwa-mem3 mem référence-日本/ref.fa reads.fq\r\n{record}\n"
    assert ascii_records(sam.encode()) == [record]
