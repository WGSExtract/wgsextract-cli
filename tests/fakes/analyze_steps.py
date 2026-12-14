"""Fake child `wgsextract` step runner for `analyze comprehensive` tests."""

from __future__ import annotations

import atexit
import contextlib
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from wgsextract_cli.cli.parser import build_parser
from wgsextract_cli.commands import _analyze_workflows as wf
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

_INFO_HEADERS = {
    "GNOMAD_AF": '##INFO=<ID=GNOMAD_AF,Number=A,Type=Float,Description="g">',
    "CLNSIG": '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="c">',
    "REVEL": '##INFO=<ID=REVEL,Number=1,Type=Float,Description="r">',
}


def write_vcf(
    path: Path,
    records: Iterable[tuple[int, str, str, str]],
    infos: Iterable[str] = (),
    header: str = "",
) -> str:
    """bgzipped, indexed single-contig VCF of (POS, ID, QUAL, INFO) A>G sites."""
    lines = [
        "##fileformat=VCFv4.2",
        "##contig=<ID=chr1,length=10000>",
        *(_INFO_HEADERS[i] for i in infos),
        *([header] if header else []),
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
        *(f"chr1\t{p}\t{i}\tA\tG\t{q}\tPASS\t{inf}" for p, i, q, inf in records),
    ]
    return fast_bgzip_index_text(path, "\n".join(lines) + "\n")


def ids(vcf: str | Path) -> list[str]:
    with gzip.open(vcf, "rt", encoding="utf-8") as handle:
        return [
            line.split("\t", 3)[2]
            for line in handle
            if line and not line.startswith("#")
        ]


# Annotated output the fake chain-annotate writes: id1 rare, id2 common and
# benign, id3 common but pathogenic.
_ANNOTATED = [
    (100, "rare", "50", "GNOMAD_AF=0.001"),
    (200, "common", "50", "GNOMAD_AF=0.3;CLNSIG=Benign"),
    (300, "patho", "50", "GNOMAD_AF=0.3;CLNSIG=Pathogenic"),
]

# Every annotation's data, as the config settings that point at it.
_ANNOTATION_DATA = {
    "clinvar": "clinvar_vcf_path",
    "revel": "revel_tsv_path",
    "phylop": "phylop_tsv_path",
    "cadd": "cadd_tsv_path",
    "gerp": "gerp_bigwig_path",
    "gnomad": "gnomad_vcf_path",
    "spliceai": "spliceai_vcf_path",
    "alphamissense": "alphamissense_vcf_path",
    "pharmgkb": "pharmgkb_vcf_path",
}

_FAKE_WGSEXTRACT = """\
import json, os, shutil, subprocess, sys
from pathlib import Path

if sys.argv[1:3] != ["-m", "wgsextract_cli.main"]:
    # Not a step, such as the keep-awake helper: the real interpreter runs it.
    sys.exit(subprocess.call([sys.executable, *sys.argv[1:]]))
home = Path({home!r})
state = json.loads((home / "state.json").read_text())
argv = sys.argv[3:]  # after `-m wgsextract_cli.main`
if argv[0].startswith("--workspace-lease="):
    argv.pop(0)
with open(home / "calls.jsonl", "a") as log:
    log.write(json.dumps(argv) + "\\n")
while argv[0].startswith("--"):
    argv = argv[2:] if argv[0] in ("--config", "--tmp-dir") else argv[1:]
name = " ".join(argv[:2]) if argv[0] in ("annotate", "call", "lineage", "vcf") else argv[0]
opt = dict(zip(argv, argv[1:]))
if name == "call small" and opt.get("--variants") == "indel":
    name += " --variants indel"
outdir = Path(opt["--outdir"])
stem = Path(opt["--input"]).stem if "--input" in opt else ""
output = {{
    "call small": outdir / f"{{stem}}_snp.vcf.gz",
    "call small --variants indel": outdir / f"{{stem}}_indel.vcf.gz",
    "annotate chain": outdir / "chain_annotated.vcf.gz",
}}.get(name)
document = {{"command": name}}
if name in state["fail"]:
    sys.exit(f"{{name}} failed")
if name == state["die"]:
    output.write_bytes(b"\\x1f\\x8b half a file")
    if state["writer"]:
        # A tool of the step that outlives it, still writing.
        writer = "import sys, time; open(sys.argv[1], 'ab').write(b'1'); time.sleep(60)"
        tool = subprocess.Popen([sys.executable, "-c", writer, str(output)],
                                start_new_session=True, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        (home / "writer.pid").write_text(str(tool.pid))
    os._exit(9)
if name == "info":
    cache = outdir / (Path(opt["--input"]).name + ".wgse_info.json")
    if not state["leave_info_cache"]:
        cache.write_text(json.dumps({{"gender": state["gender"]}}))
    document["metrics"] = {{"sex": state["gender"]}}
elif output and not (name in state["skip_existing"] and output.exists()):
    source = state["outputs"].get(name)
    if source:
        shutil.copy(source, output)
        shutil.copy(source + ".tbi", str(output) + ".tbi")
if name == "call small" and opt.get("--reference-evidence") == "gvcf":
    gvcf = outdir / f"{{stem}}_snp.indel.g.vcf.gz"
    shutil.copy(state["outputs"][name], gvcf)
    shutil.copy(state["outputs"][name] + ".tbi", str(gvcf) + ".tbi")
if name == "call small" and state["reference"]:
    # Callers name the FASTA they used only in their provenance.
    document["provenance"] = {{"reference": {{"path": state["reference"]}}}}
Path(opt["--result-file"]).write_text(json.dumps(document))
"""


@dataclass
class Run:
    """One `analyze comprehensive` run: its exit code, result document and the
    steps it ran (rather than skipped)."""

    code: int
    document: dict[str, Any]
    ran: list[str] = field(default_factory=list)

    @property
    def error(self) -> str:
        return str((self.document.get("error") or {}).get("message", ""))


@cache
def _lazy_cli_parser() -> Any:
    return build_parser(lazy=True)[0]


@dataclass(frozen=True)
class _FakeStepAssets:
    outputs: dict[str, str]
    tools_dir: Path


@cache
def _shared_fake_assets() -> _FakeStepAssets:
    root = Path(tempfile.mkdtemp(prefix="wgse-analyze-assets-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    outputs: dict[str, str] = {}
    if all(get_tool_path(t) for t in ("bgzip", "tabix", "bcftools")):
        outputs = {
            "call small": write_vcf(root / "snps.vcf.gz", [(100, "s", "50", ".")]),
            "call small --variants indel": write_vcf(
                root / "indels.vcf.gz", [(100, "i", "50", ".")]
            ),
            "annotate chain": write_vcf(
                root / "annotated.vcf.gz", _ANNOTATED, ["GNOMAD_AF", "CLNSIG"]
            ),
        }
    tools_dir = root / "tools"
    if sys.platform != "win32":
        tools_dir.mkdir(parents=True, exist_ok=True)
        vep = tools_dir / "vep"
        vep.write_text("#!/bin/sh\nprintf 'vep 112.0\\n'\n", encoding="utf-8")
        vep.chmod(0o755)
    else:
        python_tool(tools_dir, "vep", 'print("vep 112.0")')
    return _FakeStepAssets(outputs=outputs, tools_dir=tools_dir)


def _step_name_and_options(argv: list[str]) -> tuple[str, dict[str, str]]:
    tokens = list(argv)
    while tokens[0].startswith("--"):
        tokens = tokens[2:] if tokens[0] in ("--config", "--tmp-dir") else tokens[1:]
    name = (
        " ".join(tokens[:2])
        if tokens[0] in ("annotate", "call", "lineage", "vcf")
        else tokens[0]
    )
    options = dict(zip(tokens, tokens[1:], strict=False))
    if name == "call small" and options.get("--variants") == "indel":
        name += " --variants indel"
    return name, options


class FakeSteps:
    """The child `wgsextract` processes of `analyze comprehensive`."""

    def __init__(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = home
        self._monkeypatch = monkeypatch
        self._fake_python: str | None = None
        home.mkdir()
        self.gender = "Male"
        self.fail: set[str] = set()
        self.die: str | None = None
        self.writer = False
        self.skip_existing: set[str] = set()
        self.leave_info_cache = False
        self.reference: Path | None = None
        assets = _shared_fake_assets()
        self.outputs: dict[str, str] = dict(assets.outputs)
        parser = _lazy_cli_parser()

        def run_step(command: list[str], **kwargs: Any) -> Any:
            # Check the real CLI schema without importing it in every fake child.
            if command[:3] == [sys.executable, "-m", "wgsextract_cli.main"]:
                start = 4 if command[3].startswith("--workspace-lease=") else 3
                argv = command[start:]
                err_buf = io.StringIO()
                try:
                    with contextlib.redirect_stderr(err_buf):
                        parser.parse_args(argv)
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) and exc.code else 2
                    raise subprocess.CalledProcessError(
                        code, command, stderr=err_buf.getvalue()
                    ) from exc
                name, opt = _step_name_and_options(argv)
                if name != self.die:
                    return self._run_in_process(command, argv, name, opt)
            return run_command(command, **kwargs)

        monkeypatch.setattr(wf, "run_command", run_step)
        install_tool_version_cache(monkeypatch)
        data = home / "data"
        data.mkdir()
        self.config = get_config_path().read_text(encoding="utf-8")
        (home / "library").mkdir()
        genomes = home / "library" / "genomes"
        genomes.mkdir()
        (genomes / "hg38.fa").write_text(">chr1\n" + "A" * 1000 + "\n", encoding="utf-8")  # fmt: skip
        (genomes / "hg38.fa.fai").write_text(
            "chr1\t1000\t6\t1000\t1001\n", encoding="utf-8"
        )
        self.settings: dict[str, object] = {"reference_library": str(home / "library")}
        for ann, key in _ANNOTATION_DATA.items():
            (data / ann).write_text(f"{ann} release 1", encoding="utf-8")
            self.settings[key] = str(data / ann)
        (data / "vep").mkdir()
        self.settings["vep_cache_directory"] = str(data / "vep")
        # A stand-in Ensembl VEP; vep-rs's own runs are in test_vep_rs.
        self.settings["vep_engine"] = "ensembl"
        monkeypatch.setenv(
            "PATH", f"{assets.tools_dir}{os.pathsep}{os.environ['PATH']}"
        )
        clear_tool_caches()
        self.runs = 0
        self.tables = ""

    def _run_in_process(
        self,
        command: list[str],
        argv: list[str],
        name: str,
        opt: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        with open(self.home / "calls.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(argv) + "\n")
        outdir = Path(opt["--outdir"])
        stem = Path(opt["--input"]).stem if "--input" in opt else ""
        output = {
            "call small": outdir / f"{stem}_snp.vcf.gz",
            "call small --variants indel": outdir / f"{stem}_indel.vcf.gz",
            "annotate chain": outdir / "chain_annotated.vcf.gz",
        }.get(name)
        document: dict[str, Any] = {"command": name}
        if name in self.fail:
            raise subprocess.CalledProcessError(1, command, stderr=f"{name} failed\n")
        if name == "info":
            cache = outdir / (Path(opt["--input"]).name + ".wgse_info.json")
            if not self.leave_info_cache:
                cache.write_text(json.dumps({"gender": self.gender}), encoding="utf-8")
            document["metrics"] = {"sex": self.gender}
        elif output and not (name in self.skip_existing and output.exists()):
            source = self.outputs.get(name)
            if source:
                shutil.copy(source, output)
                shutil.copy(source + ".tbi", str(output) + ".tbi")
        if name == "call small" and opt.get("--reference-evidence") == "gvcf":
            gvcf = outdir / f"{stem}_snp.indel.g.vcf.gz"
            shutil.copy(self.outputs[name], gvcf)
            shutil.copy(self.outputs[name] + ".tbi", str(gvcf) + ".tbi")
        if name == "call small" and self.reference:
            document["provenance"] = {"reference": {"path": str(self.reference)}}
        Path(opt["--result-file"]).write_text(json.dumps(document), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    def install_only(self, *annotations: str) -> None:
        """Leave just these annotations' data (and VEP's cache) installed."""
        for ann, key in _ANNOTATION_DATA.items():
            if ann not in annotations:
                self.settings.pop(key, None)
        if "vep" not in annotations:
            self.settings.pop("vep_cache_directory", None)

    @property
    def calls(self) -> list[list[str]]:
        """The child command lines of the last run, without global flags."""
        log = self.home / "calls.jsonl"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if (
            log.exists()
        ) else []  # fmt: skip

    def annotated(self) -> dict[str, str]:
        """annotate chain --input -> --annotations, in the last run."""
        return {
            c[c.index("--input") + 1]: c[c.index("--annotations") + 1]
            for c in self.calls
            if "annotate chain" in " ".join(c)
        }

    def prepare(self) -> None:
        """Write the children's behaviour and the run's config."""
        (self.home / "calls.jsonl").unlink(missing_ok=True)
        if self.die is not None:
            if self._fake_python is None:
                self._fake_python = str(
                    python_tool(
                        self.home / "bin",
                        "python",
                        _FAKE_WGSEXTRACT.format(home=str(self.home)),
                    )
                )
                self._monkeypatch.setattr(sys, "executable", self._fake_python)
            (self.home / "state.json").write_text(json.dumps({
                "gender": self.gender, "fail": sorted(self.fail), "die": self.die,
                "writer": self.writer, "skip_existing": sorted(self.skip_existing),
                "leave_info_cache": self.leave_info_cache, "outputs": self.outputs,
                "reference": str(self.reference) if self.reference else None,
            }), encoding="utf-8")  # fmt: skip
        # Literal strings: TOML would read a Windows path's backslashes as escapes.
        get_config_path().write_text(
            self.config
            + "".join(f"{k} = '{v}'\n" for k, v in self.settings.items())
            + self.tables, encoding="utf-8"
        )  # fmt: skip

    def run(self, *argv: str) -> Run:
        self.prepare()
        self.runs += 1
        document = self.home / f"result-{self.runs}.json"
        code = 0
        try:
            main(["analyze", "comprehensive", *argv, "--result-file", str(document)])
        except SystemExit as error:
            code = int(error.code or 0)
        result = json.loads(document.read_text(encoding="utf-8")) if document.exists() else {}  # fmt: skip
        steps = (result.get("details") or {}).get("steps") or []
        ran = [s["step"] for s in steps if s["action"] == "run"]
        return Run(code, result, ran)
