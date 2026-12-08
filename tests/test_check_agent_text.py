"""The agent-text check keeps instruction aliases intact and their links live."""

import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.check_agent_text import ALIASES, ROOT, is_alias, is_git_symlink, main


def git(root: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        input=stdin,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    ).stdout


def instructions_tree(root: Path, agents: str, *, git_symlinks: bool = True) -> Path:
    (root / "AGENTS.md").write_text(agents, encoding="utf-8")
    (root / "gui").mkdir()
    (root / "gui/AGENTS.md").write_text("# Desktop\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs/guide.md").write_text("# Guide\n\n## Long runs\n", encoding="utf-8")
    skill = root / ".agents/skills/example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "See [runs](../../../docs/guide.md#long-runs).\n", encoding="utf-8"
    )
    (root / ".github").mkdir()
    if git_symlinks:
        git(root, "init", "-q")
    for alias, target in ALIASES.items():
        # The text form is what Git writes for a symlink when symlinks are off.
        (root / alias).write_text(target, encoding="utf-8")
        if git_symlinks:
            blob = git(root, "hash-object", "-w", "--stdin", stdin=target).strip()
            git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},{alias}")
    return root


def test_agent_text_check_passes_on_this_checkout() -> None:
    assert main([]) == 0


def test_agent_text_hook_always_runs() -> None:
    config = yaml.safe_load(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hooks = [
        hook
        for repo in config["repos"]
        for hook in repo["hooks"]
        if hook["id"] == "agent-text"
    ]
    assert len(hooks) == 1
    assert hooks[0]["always_run"] is True
    assert hooks[0]["pass_filenames"] is False
    assert "files" not in hooks[0]


def test_agent_text_check_accepts_live_links_and_aliases(tmp_path: Path) -> None:
    agents = (
        "# Rules\n\n"
        'See the [guide](docs/guide.md#long-runs "Long runs"), '
        "[again](docs/guide.md#long-runs 'Long runs') and [#1](#rules).\n"
    )
    assert main(["--root", str(instructions_tree(tmp_path, agents))]) == 0


@pytest.mark.parametrize(
    ("link", "diagnostic"),
    [
        ("[setup](docs/missing.md)", "AGENTS.md:3: link target docs/missing.md"),
        (
            '[setup](docs/missing.md "Setup")',
            "AGENTS.md:3: link target docs/missing.md",
        ),
        (
            "[setup](docs/missing.md 'Setup')",
            "AGENTS.md:3: link target docs/missing.md",
        ),
        ("[runs](docs/guide.md#short-runs)", "AGENTS.md:3: link anchor"),
        ('[runs](docs/guide.md#short-runs "Runs")', "AGENTS.md:3: link anchor"),
        ("[runs](docs/guide.md#short-runs 'Runs')", "AGENTS.md:3: link anchor"),
        ("[top](#absent)", "link anchor #absent matches no heading"),
    ],
)
def test_agent_text_check_rejects_dead_links(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], link: str, diagnostic: str
) -> None:
    root = instructions_tree(tmp_path, f"# Rules\n\n{link}\n")
    assert main(["--root", str(root)]) == 1
    assert diagnostic in capsys.readouterr().err


def test_agent_text_check_rejects_a_copied_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n")
    (root / "CLAUDE.md").write_text("# Rules\n", encoding="utf-8")
    assert main(["--root", str(root)]) == 1
    assert "CLAUDE.md: must be a symlink to AGENTS.md" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("missing", "alias", "target"),
    [
        ("AGENTS.md", "CLAUDE.md", "AGENTS.md"),
        ("gui/AGENTS.md", "gui/CLAUDE.md", "AGENTS.md"),
    ],
)
def test_agent_text_check_rejects_missing_instruction_file_and_dangling_alias(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
    alias: str,
    target: str,
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n")
    (root / missing).unlink()
    assert main(["--root", str(root)]) == 1
    err = capsys.readouterr().err
    assert f"{missing}: required instruction file is missing" in err
    assert f"{alias}: symlink target {target} does not exist" in err


def test_agent_text_check_rejects_dangling_os_symlink_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n", git_symlinks=False)
    for alias, target in ALIASES.items():
        alias_path = root / alias
        alias_path.unlink()
        try:
            alias_path.symlink_to(target)
        except OSError:
            pytest.skip("symlinks are unavailable")
    (root / "gui/AGENTS.md").unlink()
    assert main(["--root", str(root)]) == 1
    err = capsys.readouterr().err
    assert "gui/AGENTS.md: required instruction file is missing" in err
    assert "gui/CLAUDE.md: symlink target AGENTS.md does not exist" in err
    assert ".github/copilot-instructions.md" not in err


def test_agent_text_check_normalizes_windows_symlink_separators(
    tmp_path: Path,
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n", git_symlinks=False)
    copilot = root / ".github/copilot-instructions.md"
    copilot.unlink()
    try:
        copilot.symlink_to(r"..\AGENTS.md")
    except OSError:
        pytest.skip("symlinks are unavailable")
    assert is_alias(
        root, ".github/copilot-instructions.md", "../AGENTS.md", symlink_sep="\\"
    )
    assert not is_alias(
        root, ".github/copilot-instructions.md", "../AGENTS.md", symlink_sep="/"
    )


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_agent_text_check_accepts_core_symlinks_false_clone(
    tmp_path: Path, ending: str
) -> None:
    origin_dir = tmp_path / "origin"
    origin_dir.mkdir()
    origin = instructions_tree(origin_dir, "# Rules\n")
    git(origin, "config", "user.name", "Test")
    git(origin, "config", "user.email", "test@example.com")
    git(
        origin,
        "add",
        "AGENTS.md",
        "gui/AGENTS.md",
        "docs/guide.md",
        ".agents/skills/example/SKILL.md",
    )
    git(origin, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial")

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "-c", "core.symlinks=false", "clone", "-q", str(origin), str(clone)],
        check=True,
    )
    for alias, target in ALIASES.items():
        alias_path = clone / alias
        assert not alias_path.is_symlink()
        if ending:
            alias_path.write_bytes((target + ending).encode("utf-8"))

    assert is_git_symlink(clone, r".github\copilot-instructions.md")
    assert main(["--root", str(clone)]) == 0


def test_agent_text_check_rejects_extra_lines_in_core_symlinks_false_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n")
    (root / ".github/copilot-instructions.md").write_bytes(b"../AGENTS.md\r\n\r\n")
    assert main(["--root", str(root)]) == 1
    assert (
        ".github/copilot-instructions.md: must be a symlink to ../AGENTS.md"
        in capsys.readouterr().err
    )


def test_agent_text_check_rejects_regular_file_alias_with_target_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n")
    git(root, "rm", "-qf", "--cached", "CLAUDE.md")
    git(root, "add", "CLAUDE.md")
    assert git(root, "ls-files", "-s", "--", "CLAUDE.md").startswith("100644 ")
    assert main(["--root", str(root)]) == 1
    assert "CLAUDE.md: must be a symlink to AGENTS.md" in capsys.readouterr().err


def test_agent_text_check_rejects_text_alias_outside_git(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n", git_symlinks=False)
    assert main(["--root", str(root)]) == 1
    assert "CLAUDE.md: must be a symlink to AGENTS.md" in capsys.readouterr().err
