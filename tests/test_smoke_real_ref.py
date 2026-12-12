import gzip
import os
import shutil

import pytest

from tests.fakes.in_process_cli import install_spawn_hooks
from tests.http_server import serving
from tests.smoke_utils import check_tool, ensure_fake_data
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import run_cli_in_process
from wgsextract_cli.core import gene_map as gm

pytestmark = [
    pytest.mark.shared_fake_data,
    pytest.mark.usefixtures("reuse_tool_versions"),
]

# Base directory for the CLI project
CLI_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FAKE_DIR = os.path.join(CLI_ROOT, "out/fake_30x")

_MINI_REFGENE = gzip.compress(
    b"0\tNM_1\tchr17\t+\t43044294\t43125364\t43045677\t43124115\t1\t"
    b"43044294,\t43125364,\t0\tBRCA1\tcmpl\tcmpl\t0,\n"
)


def run_cli(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    merged_env = {**os.environ, **env} if env else None
    return run_cli_in_process(args, env=merged_env)


@pytest.fixture(autouse=True)
def _cache_bwa_index(monkeypatch: pytest.MonkeyPatch) -> None:
    install_spawn_hooks(monkeypatch, cache_bwa_index=True)


@pytest.fixture(scope="session", autouse=True)
def shared_fake_data():
    """Ensure fake data exists for all tests in this session."""
    ensure_fake_data(FAKE_DIR)


class TestRefBasicsSmoke:
    """Ported from test_ref_basics.sh and test_ref_download_index.sh"""

    @pytest.fixture(autouse=True)
    def setup_ref(self, tmp_path):
        self.outdir = str(tmp_path)
        self.ref = os.path.join(FAKE_DIR, "fake_ref.fa")
        self.local_ref = os.path.join(self.outdir, "test_ref.fa")
        shutil.copy(self.ref, self.local_ref)

    @pytest.mark.skipif(not check_tool("samtools"), reason="samtools missing")
    def test_ref_index_verify(self):
        # 1. Index
        rc, stdout, stderr = run_cli(["ref", "index", "--ref", self.local_ref])
        assert rc == 0
        assert os.path.exists(self.local_ref + ".fai")

        # 2. Verify
        rc, stdout, stderr = run_cli(["ref", "verify", "--ref", self.local_ref])
        assert rc == 0
        assert "valid" in stdout or "valid" in stderr


class TestRefLibrarySmoke:
    """Ported from test_ref_library_basics.sh and test_ref_databases.sh"""

    @pytest.fixture(autouse=True)
    def setup_lib(self, tmp_path):
        self.outdir = str(tmp_path)
        # Mock a small library structure
        self.reflib = os.path.join(self.outdir, "reflib")
        os.makedirs(os.path.join(self.reflib, "genomes"), exist_ok=True)
        os.makedirs(os.path.join(self.reflib, "downloads"), exist_ok=True)

    def test_ref_gene_map(self, monkeypatch: pytest.MonkeyPatch):
        # Serve a local refGene archive so the smoke run exercises the real HTTP
        # download, parsing and indexing path offline without hitting GitHub/UCSC.
        files = {f"refGene_{build}.txt.gz": _MINI_REFGENE for build in gm.GENE_MAP_URLS}
        with serving(None, files) as server:
            monkeypatch.setattr(
                gm,
                "GENE_MAP_URLS",
                {
                    build: server.url_for(f"refGene_{build}.txt.gz")
                    for build in gm.GENE_MAP_URLS
                },
            )
            rc, stdout, stderr = run_cli(["ref", "gene-map", "--ref", self.reflib])
        assert rc == 0, stderr
        assert "Downloading" in stdout or "Downloading" in stderr

    def test_ref_databases_list(self):
        # The CLI 'ref' command doesn't have 'databases --list', it has individual dl commands or library --list
        rc, stdout, _stderr = run_cli(
            ["ref", "library", "--list", "--ref", self.reflib]
        )
        assert rc == 0
        assert "REFERENCE LIBRARY" in stdout
        assert "hg38" in stdout
