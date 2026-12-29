"""GitHub output matching must not lose producer failures or race SIGPIPE (#3180)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
CI_POLICY = True


def _run_step(
    tmp_path: Path,
    workflow: str,
    job: str,
    step_name: str,
    output: str,
    status: int,
    *,
    pipefail: bool = True,
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("requires Bash to execute the Ubuntu workflow step")
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    step = next(s for s in document["jobs"][job]["steps"] if s.get("name") == step_name)
    (tmp_path / "response").write_text(output, encoding="utf-8")
    # Only replace the external API and retry delay. Real cat, grep and Bash
    # exercise producer completion and pipefail, including the large response.
    script = """
    gh() {
      if [[ "$1 $2" == 'release upload' ]]; then
        echo uploaded
      else
        echo queried >> queries
        cat response && return "$PRODUCER_STATUS"
      fi
    }
    sleep() { :; }
    """ + step["run"]
    return subprocess.run(
        [
            bash,
            "--noprofile",
            "--norc",
            "-e",
            *(["-o", "pipefail"] if pipefail else []),
            "-c",
            script,
        ],
        cwd=tmp_path,
        env=os.environ
        | {
            "PRODUCER_STATUS": str(status),
            "GITHUB_REPOSITORY": "example/repo",
            "GITHUB_SHA": "abc123",
            "SARIF_ID": "123",
            "CATEGORY": "/language:python",
            "TAG": "reference-genomes-1",
            "FINAL": "genome.fa.gz",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize(
    ("output", "status", "confirmed"),
    [
        pytest.param("true\n", 0, True, id="match"),
        pytest.param("false\n", 0, False, id="no-match"),
        pytest.param("true\n", 23, False, id="producer-fails-after-match"),
    ],
)
def test_codeql_confirmation_checks_producer_status(
    tmp_path: Path, output: str, status: int, confirmed: bool
) -> None:
    result = _run_step(
        tmp_path,
        "codeql.yml",
        "analyze",
        "Confirm the reused configuration",
        output,
        status,
    )
    assert result.returncode == (0 if confirmed else 1), result.stderr
    assert ("The pull request has" in result.stdout) == confirmed
    assert ("::error::Upload" in result.stdout) == (not confirmed)
    assert (tmp_path / "queries").read_text().splitlines() == ["queried"] * (
        1 if confirmed else 5
    )


@pytest.mark.parametrize("pipefail", [False, True], ids=["bash-e", "bash-e-pipefail"])
@pytest.mark.parametrize(
    ("output", "status", "exit_code", "uploaded"),
    [
        pytest.param("genome.fa.gz\n", 0, 0, False, id="match"),
        pytest.param("other.fa.gz\n", 0, 0, True, id="no-match"),
        pytest.param("genomeXfaXgz\n", 0, 0, True, id="literal-match-only"),
        pytest.param("prefix-genome.fa.gz\n", 0, 0, True, id="whole-line-only"),
        pytest.param("genome.fa.gz\n", 23, 0, True, id="producer-fails-after-match"),
        pytest.param("", 23, 0, True, id="producer-fails-without-output"),
        # Far larger than a pipe buffer: grep exits on the first line while the
        # producer still has data to write. No timing or mocked SIGPIPE needed.
        pytest.param(
            "genome.fa.gz\n" + "other.fa.gz\n" * 100_000,
            0,
            0,
            False,
            id="large-list-early-match",
        ),
    ],
)
def test_mirror_asset_check_waits_for_producer(
    tmp_path: Path,
    output: str,
    status: int,
    exit_code: int,
    uploaded: bool,
    pipefail: bool,
) -> None:
    """A failed listing must take the upload branch even with Bash errexit."""
    result = _run_step(
        tmp_path,
        "mirror_reference_genomes.yml",
        "mirror",
        "Upload it to the release",
        output,
        status,
        pipefail=pipefail,
    )
    assert result.returncode == exit_code, result.stderr
    assert ("uploaded" in result.stdout) == uploaded
    assert ("keeping that copy" in result.stdout) == (status == 0 and not uploaded)
