"""Install Lab upgrades a published CLI, not GitHub's latest data release."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

CI_POLICY = True
ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/install_lab.yml"


def release(
    tag: str, *, draft: bool = False, prerelease: bool = False
) -> dict[str, object]:
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


@pytest.mark.skipif(sys.platform == "win32", reason="Ubuntu workflow uses Bash")
@pytest.mark.parametrize(
    ("pages", "api_status", "expected"),
    [
        (
            [
                [release("reference-bootstrap-v1.0.3"), release("v0.9.9")],
                [release("v0.16.1"), release("v0.10.0")],
            ],
            0,
            "v0.16.1",
        ),
        (
            [
                [
                    release("v9.0.0", draft=True),
                    release("v8.0.0", prerelease=True),
                    release("v7.0.0rc1"),
                    release("v0.16.1"),
                ]
            ],
            0,
            "v0.16.1",
        ),
        ([[release("v0.16.9"), release("v0.16.10")]], 0, "v0.16.10"),
        ([[release("v９.0.0"), release("v0.16.1")]], 0, "v0.16.1"),
        ([[release("v９.0.0")]], 0, None),
        (
            [[release("v1.0.0", draft=True), release("v2.0.0", prerelease=True)]],
            0,
            None,
        ),
        ([[release("reference-bootstrap-v1.0.3")]], 0, None),
        ([[]], 0, None),
        ([[release("v1.2"), release("v1.2.3.4"), release("1.2.3")]], 0, None),
        ([], 0, None),
        ({"message": "API error"}, 0, None),
        ([[{"tag_name": "v0.16.1", "draft": "false", "prerelease": False}]], 0, None),
        ("<html>bad gateway", 0, None),
        ([], 1, None),
    ],
)
def test_2816_linux_update_from_uses_only_a_published_stable_cli(
    tmp_path: Path, pages: object, api_status: int, expected: str | None
) -> None:
    """Run the workflow's lookup/update shell with only API and lab boundaries faked."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    linux = workflow["jobs"]["linux"]
    steps = linux["steps"]
    update = next(
        step
        for step in steps
        if step.get("name") == "Update the latest published release to this tree"
    )
    for scope in (workflow, linux, update):
        assert {"GH_TOKEN", "GITHUB_TOKEN"}.isdisjoint(scope.get("env", {}))
    assert update["env"] == {"CLI_RELEASE": "${{ steps.cli-release.outputs.tag }}"}
    lookup = next((step for step in steps if step.get("id") == "cli-release"), None)
    binary = tmp_path / "bin"
    binary.mkdir()
    payload = tmp_path / "releases.json"
    payload.write_text(
        pages if isinstance(pages, str) else json.dumps(pages), encoding="utf-8"
    )
    calls = tmp_path / "lab-args.json"
    api_args = tmp_path / "api-args.json"
    scripts = {
        "gh": f"""import json, sys
from pathlib import Path
Path({str(api_args)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')
print(Path({str(payload)!r}).read_text(encoding='utf-8'))
sys.exit({api_status})
""",
        "curl": "print('https://github.com/WGSExtract/wgsextract-cli/releases/tag/reference-bootstrap-v1.0.3')\n",
        "python3": f"""import json, os, sys
from pathlib import Path
if sys.argv[1] == 'scripts/installlab/lab.py':
    assert 'GH_TOKEN' not in os.environ
    assert 'GITHUB_TOKEN' not in os.environ
    Path({str(calls)!r}).write_text(json.dumps(sys.argv[2:]), encoding='utf-8')
else:
    # Keep permanent API errors fast without changing the production retry policy.
    if sys.argv[1:3] == ['-m', 'scripts.ci_installlab_release']:
        import runpy, time
        time.sleep = lambda seconds: None
        sys.argv = ['scripts.ci_installlab_release', *sys.argv[3:]]
        runpy.run_module('scripts.ci_installlab_release', run_name='__main__')
    else:
        os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""",
    }
    for name, body in scripts.items():
        path = binary / name
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o755)
    output = tmp_path / "output"
    env = {
        **os.environ,
        "PATH": f"{binary}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_OUTPUT": str(output),
        "PYTHONPATH": str(ROOT),
    }
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    if lookup:
        assert lookup["env"] == {"GH_TOKEN": "${{ github.token }}"}
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", lookup["run"]],
            cwd=ROOT,
            env={**env, "GH_TOKEN": "test-token"},
            text=True,
            capture_output=True,
            timeout=20,
        )
        if result.returncode == 0:
            env["CLI_RELEASE"] = (
                output.read_text(encoding="utf-8").strip().removeprefix("tag=")
            )
    if not lookup or result.returncode == 0:
        command = update["run"].replace(
            "${{ inputs.no_apt_cache && '--no-apt-cache' || '' }}", ""
        )
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", command],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
    if expected is None:
        assert result.returncode != 0, result.stdout + result.stderr
        assert not calls.exists(), "Failed lookup must not start an upgrade"
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        lab_args = json.loads(calls.read_text(encoding="utf-8"))
        assert lab_args[:2] == ["run", "linux"]
        assert lab_args.count("--update-from") == 1
        assert lab_args[lab_args.index("--update-from") + 1] == expected
        assert lab_args[lab_args.index("--out") + 1] == "out/installlab/ci-linux-update"
        assert lookup is not None
        gh_args = json.loads(api_args.read_text(encoding="utf-8"))
        assert gh_args[0] == "api"
        assert "--paginate" in gh_args
        assert "--slurp" in gh_args
        assert "repos/owner/repo/releases?per_page=100" in gh_args
