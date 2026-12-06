"""The agent-text check keeps always-loaded instructions small and their links live."""

from pathlib import Path

import pytest

from scripts.check_agent_text import ALIASES, ALWAYS_LOADED_BUDGETS, main


def instructions_tree(root: Path, agents: str) -> Path:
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
    for alias, target in ALIASES.items():
        # The text form is what Git writes for a symlink when symlinks are off.
        (root / alias).write_text(target, encoding="utf-8")
    return root


def test_agent_text_check_passes_on_this_checkout() -> None:
    assert main([]) == 0


def test_agent_text_check_accepts_live_links_and_aliases(tmp_path: Path) -> None:
    agents = "# Rules\n\nSee the [guide](docs/guide.md#long-runs) and [#1](#rules).\n"
    assert main(["--root", str(instructions_tree(tmp_path, agents))]) == 0


@pytest.mark.parametrize(
    ("link", "diagnostic"),
    [
        ("[setup](docs/missing.md)", "AGENTS.md:3: link target docs/missing.md"),
        ("[runs](docs/guide.md#short-runs)", "AGENTS.md:3: link anchor"),
        ("[top](#absent)", "link anchor #absent matches no heading"),
    ],
)
def test_agent_text_check_rejects_dead_links(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], link: str, diagnostic: str
) -> None:
    root = instructions_tree(tmp_path, f"# Rules\n\n{link}\n")
    assert main(["--root", str(root)]) == 1
    assert diagnostic in capsys.readouterr().err


def test_agent_text_check_rejects_growth_past_the_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    padding = "x" * ALWAYS_LOADED_BUDGETS["AGENTS.md"]
    root = instructions_tree(tmp_path, f"# Rules\n\n{padding}\n")
    assert main(["--root", str(root)]) == 1
    assert "always-loaded budget" in capsys.readouterr().err


def test_agent_text_check_rejects_a_copied_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = instructions_tree(tmp_path, "# Rules\n")
    (root / "CLAUDE.md").write_text("# Rules\n", encoding="utf-8")
    assert main(["--root", str(root)]) == 1
    assert "CLAUDE.md: must be a symlink to AGENTS.md" in capsys.readouterr().err
