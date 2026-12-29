"""#3105: uninstalling removes the shared cache entries only that install uses.

The CLI's own commands write the caches here, and the real uninstallers read
the records, so the two sides of the format can't drift apart.
"""

import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.fake_tool_launchers import python_tool
from tests.htslib_helpers import bgzip_index, needs_tools, write_fasta
from wgsextract_cli import api
from wgsextract_cli.core import install_record, process_registry
from wgsextract_cli.core.cache_records import record_cache_use
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.runtime_discovery import runtime_on_path

ROOT = Path(__file__).resolve().parents[1]
MODEL = "dna_r10.4.1_e8.2_400bps_fast@v5.0.0"
# Logs downloads as Dorado does. During a run it runs the command in during.json.
_DORADO = f"""
import json, os, subprocess, sys
if sys.argv[1:] == ["--version"]:
    sys.exit(print("1.0.0"))
model = os.path.join(sys.argv[sys.argv.index("--models-directory") + 1], {MODEL!r})
if not os.path.isdir(model):
    print("[info]  - downloading {MODEL} with httplib", file=sys.stderr, flush=True)
    if "offline.pod5" in " ".join(sys.argv):
        sys.exit("[error] Failed to download {MODEL}")
    os.makedirs(model)
during = os.path.join(os.path.dirname(os.path.abspath(__file__)), "during.json")
if os.path.exists(during):
    command, env = json.load(open(during, encoding="utf-8"))
    subprocess.run(command, env=env, check=True, stdout=sys.stderr)
if "fail.pod5" in " ".join(sys.argv):
    sys.exit("dorado: out of memory")
print("@RG\\tID:r\\tDS:basecall_model={MODEL}")
print("read1\\t4\\t*\\t0\\t0\\t*\\t*\\t0\\t0\\tACGT\\t5555\\tRG:Z:r")
"""


class Uninstall:
    """An uninstaller of this repository, run on an install."""

    def __init__(self, home: Path, *, posix: bool) -> None:
        self.posix = posix
        self.env = {**os.environ, "POWERSHELL_TELEMETRY_OPTOUT": "1"}
        if not posix and sys.platform != "win32":
            # PowerShell on macOS and Linux keeps a cache of its own in ~/.cache.
            self.env["HOME"] = str(home.parent)

    def command(self, install: Path) -> list[str]:
        if self.posix:
            return ["sh", str(install / "uninstall.sh"), "--yes", "--keep-pixi"]
        shell = runtime_on_path("pwsh", "powershell.exe")
        assert shell
        return [
            shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(ROOT / "scripts/windows_install_layout.ps1"),
            "-Action", "RemoveCaches", "-Root", str(install / "app"),
        ]  # fmt: skip

    def start(self, install: Path) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self.command(install),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def __call__(self, install: Path, *, status: int = 0) -> str:
        process = self.start(install)
        try:
            output, _ = process.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            process_registry.terminate_trees([process])
            process.communicate()
            raise
        assert process.returncode == status, output
        return output


def _wait_for_lock_attempt(process, marker: Path) -> None:
    deadline = time.monotonic() + 30
    while not marker.exists():
        if process.poll() is not None or time.monotonic() >= deadline:
            process_registry.terminate_trees([process])
            output, _ = process.communicate(timeout=120)
            raise AssertionError(
                f"Uninstaller did not reach a contended cache lock: {output}"
            )
        time.sleep(0.005)


def _observe_uninstall_lock(
    uninstall: Uninstall, marker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if uninstall.posix:
        folder = marker.with_name(marker.name + "-tools")
        folder.mkdir()
        original_path = uninstall.env["PATH"]
        for name in ("flock", "lockf", "perl"):
            tool = shutil.which(name, path=original_path)
            if tool is None:
                continue
            real = str(Path(tool).resolve())
            code = f"""import os, subprocess, sys
from pathlib import Path
real = {real!r}
name = {name!r}
arguments = sys.argv[1:]
probe = arguments.copy()
if name == 'flock':
    probe[probe.index('-w') + 1] = '0'
elif name == 'lockf':
    probe[probe.index('-t') + 1] = '0'
else:
    probe[-1] = '0'
    probe[probe.index('-e') + 1] = probe[probe.index('-e') + 1].replace('sleep 1', '')
result = subprocess.run([real, *probe], pass_fds=(9,), capture_output=True)
expected = 75 if name == 'lockf' else 1
if result.returncode != expected:
    raise SystemExit('lock probe did not report contention: ' + repr(result.stderr))
Path({str(marker)!r}).write_text('blocked', encoding='utf-8')
os.execv(real, [real, *arguments])
"""
            python_tool(folder, name, code)
        uninstall.env["PATH"] = str(folder) + os.pathsep + original_path
    else:
        original_command = uninstall.command
        source = (ROOT / "scripts/windows_install_layout.ps1").read_text(
            encoding="utf-8"
        )
        anchor = "            Start-Sleep -Milliseconds 500"
        assert source.count(anchor) == 1
        escaped = str(marker).replace("'", "''")
        observed = marker.with_suffix(".ps1")
        observed.write_text(
            source.replace(
                anchor,
                f"            [IO.File]::WriteAllText('{escaped}', 'blocked')\n"
                + anchor,
            ),
            encoding="utf-8",
        )

        def command(install):
            argv = original_command(install)
            argv[argv.index("-File") + 1] = str(observed)
            return argv

        monkeypatch.setattr(uninstall, "command", command)


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The cache folder of a user whose ~/.cache doesn't exist yet."""
    home = tmp_path / "h"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("XDG_CACHE_HOME")
    return home / ".cache" / "wgsextract"


@pytest.fixture(params=["posix", "powershell"])
def uninstall(request: pytest.FixtureRequest, cache: Path) -> Uninstall:
    posix = request.param == "posix"
    if posix and sys.platform == "win32":
        pytest.skip("uninstall.sh is the macOS and Linux uninstaller")
    if not posix and not runtime_on_path("pwsh", "powershell.exe"):
        pytest.skip("PowerShell is unavailable")
    return Uninstall(cache.parents[1], posix=posix)


def only_lockers(uninstall: Uninstall, folder: Path, *lockers: str) -> None:
    """Give uninstall.sh the system's tools, but of those that lock only these."""
    folder.mkdir()
    for source in (Path("/usr/bin"), Path("/bin")):
        for tool in source.iterdir():
            link = folder / tool.name
            if tool.name not in {"flock", "lockf", "perl"} - set(lockers):
                if not link.is_symlink():
                    link.symlink_to(tool)
    uninstall.env["PATH"] = str(folder)


@pytest.fixture
def use_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], Path]:
    """Make the CLI run as the named install, created if missing."""

    def use(name: str) -> Path:
        install = tmp_path / name
        app = install / "app"
        app.mkdir(parents=True, exist_ok=True)
        (app / "pixi.toml").touch()
        shutil.copyfile(ROOT / "uninstall.sh", install / "uninstall.sh")
        monkeypatch.setattr(install_record, "source_checkout_root", lambda: app)
        monkeypatch.setitem(settings, "state_directory", str(app / "state"))
        return install

    return use


@pytest.fixture
def basecall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Basecall ``pod5``; Dorado runs ``during``, a command and its environment."""
    monkeypatch.setitem(settings, "allow_reference_downloads", True)
    tools = tmp_path / "tools"
    tools.mkdir()
    dorado = python_tool(tools, "dorado", _DORADO)

    def run(
        pod5: str = "reads.pod5",
        during: tuple[list[str], dict[str, str]] | None = None,
    ) -> None:
        hook = tools / "during.json"
        hook.unlink(missing_ok=True)
        if during:
            hook.write_text(json.dumps(during), encoding="utf-8")
        source = tmp_path / pod5
        source.touch()
        api.reads.basecall(
            api.ReadsBasecallParams(
                input=source,
                model="fast",
                device="cpu",
                dorado_path=str(dorado),
                outdir=tmp_path / "basecalled",
            )
        )

    return run


@needs_tools("bcftools", "bgzip", "tabix", "samtools", "minimap2")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_3105_uninstall_removes_the_caches_its_commands_created(
    tmp_path: Path,
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    install = use_install("one")
    bases = "".join(random.Random(3105).choices("ACGT", k=4000))
    fasta = write_fasta(tmp_path / "genome.fa", {"chr1": bases})
    alt = "A" if bases[99] != "A" else "C"
    plain = tmp_path / "sites.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=4000>\n"
        '##INFO=<ID=AF,Number=A,Type=Float,Description="Frequency">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"chr1\t100\t.\t{bases[99]}\t{alt}\t.\tPASS\tAF=0.5\n",
        encoding="utf-8",
    )
    sites = Path(bgzip_index(plain))
    api.annotate.gnomad(
        api.AnnotateGnomadParams(
            input=sites, ref=fasta, gnomad_file=sites, outdir=tmp_path / "annotated"
        )
    )
    api.ref.index(
        api.RefIndexParams(ref=fasta, aligner="minimap2", preset="map-ont", threads=1)
    )
    basecall()
    assert (cache / "dorado-models" / MODEL).is_dir()
    assert list((cache / "normalized-resources").glob("*/resource.vcf.gz"))

    uninstall(install)

    assert not cache.parent.exists()


def test_3105_uninstall_keeps_what_other_installs_use_or_nobody_recorded(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    """The last install to use a model removes it, whichever downloaded it."""
    models = cache / "dorado-models"
    (models / "downloaded by hand").mkdir(parents=True)
    first = use_install("one")
    basecall()
    second = use_install("two")
    basecall()

    assert "another install uses" in uninstall(first)
    assert (models / MODEL).is_dir()

    uninstall(second)
    assert [path.name for path in models.iterdir()] == ["downloaded by hand"]
    assert [path.name for path in cache.iterdir()] == ["dorado-models"]


def test_3105_reusing_an_unrecorded_model_does_not_claim_it(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    (cache / "dorado-models" / MODEL).mkdir(parents=True)
    install = use_install("one")
    basecall()
    uninstall(install)
    assert (cache / "dorado-models" / MODEL).is_dir()


def test_3105_a_model_found_unrecorded_is_kept_when_its_maker_is_uninstalled(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    """Two runs can overlap: one finds a model before the other records it."""
    model = cache / "dorado-models" / MODEL
    model.mkdir(parents=True)
    use_install("one")
    basecall()
    maker = use_install("two")
    record_cache_use(model, created=True)
    uninstall(maker)
    assert model.is_dir()


def test_3105_a_failed_basecall_still_records_the_downloaded_model(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    install = use_install("one")
    with pytest.raises(api.CommandFailed, match="Dorado failed"):
        basecall("fail.pod5")
    assert (cache / "dorado-models" / MODEL).is_dir()
    uninstall(install)
    assert not cache.parent.exists()


@pytest.mark.parametrize("linked", ["entry", "area", "cache"])
def test_3105_uninstall_never_follows_a_link_out_of_the_cache(
    tmp_path: Path,
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
    linked: str,
) -> None:
    install = use_install("one")
    basecall()
    link = {
        "entry": cache / "dorado-models" / MODEL,
        "area": cache / "dorado-models",
        "cache": cache,
    }[linked]
    elsewhere = tmp_path / "elsewhere"
    link.rename(elsewhere)
    try:
        link.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")
    kept = sorted(path.relative_to(elsewhere) for path in elsewhere.rglob("*"))

    assert "eeping cached data" in uninstall(install)

    assert link.is_symlink()
    assert sorted(path.relative_to(elsewhere) for path in elsewhere.rglob("*")) == kept


def test_3105_uninstall_waits_for_an_install_that_is_recording_its_use(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the shared lock, the entry went between the other install's check
    that it exists and its use."""
    install = use_install("one")
    basecall()
    marker = cache.parents[2] / "uninstall-lock-attempt"
    _observe_uninstall_lock(uninstall, marker, monkeypatch)
    with exclusive_lock(cache / "installs" / "records"):
        process = uninstall.start(install)
        _wait_for_lock_attempt(process, marker)
        assert process.poll() is None
        use = cache / "installs" / "other" / "dorado-models" / MODEL
        use.parent.mkdir(parents=True)
        use.touch()
    output, _ = process.communicate(timeout=120)
    assert process.returncode == 0, output
    assert (cache / "dorado-models" / MODEL).is_dir()
    assert use.is_file()


def test_3105_recording_waits_for_an_uninstall_and_survives_its_cleanup(
    cache: Path, use_install: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_install("one")
    entry = cache / "dorado-models" / "new"
    guard = cache / "installs" / "records.guard"
    guard.parent.mkdir(parents=True)
    from contextlib import contextmanager

    from wgsextract_cli.core import cache_records

    attempted = threading.Event()

    @contextmanager
    def observed_lock(path, *args, **kwargs):
        assert Path(path) == guard.with_suffix("")
        checks = 0
        original_checkpoint = kwargs.pop("checkpoint", None)

        def checkpoint():
            nonlocal checks
            if original_checkpoint is not None:
                original_checkpoint()
            checks += 1
            if checks == 2:
                attempted.set()

        with exclusive_lock(path, *args, checkpoint=checkpoint, **kwargs):
            yield

    monkeypatch.setattr(cache_records, "exclusive_lock", observed_lock)
    recorder = threading.Thread(target=record_cache_use, args=(entry,))
    with exclusive_lock(guard.with_suffix("")):
        recorder.start()
        assert attempted.wait(30), "recorder did not retry the held lock"
        assert not list(cache.glob("installs/*/dorado-models/new"))
        if sys.platform != "win32":
            # As uninstall.sh does; Windows refuses while the recorder has it open.
            guard.unlink()
    recorder.join(timeout=30)
    assert len(list(cache.glob("installs/*/dorado-models/new"))) == 1
    assert guard.is_file()


def test_3105_uninstalling_another_install_keeps_models_a_running_dorado_uses(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    first = use_install("one")
    basecall()
    other = cache / "dorado-models" / "other model"
    other.mkdir()
    record_cache_use(other, created=True)
    second = use_install("two")

    basecall(during=(uninstall.command(first), uninstall.env))

    assert (cache / "dorado-models" / MODEL).is_dir()
    assert other.is_dir(), "Dorado may be using any of the models"
    assert not list(cache.glob("installs/*/running/*/*"))
    uninstall(second)
    assert not (cache / "dorado-models" / MODEL).exists()


def test_3105_a_killed_run_does_not_protect_models_after_the_next_run(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    first = use_install("one")
    basecall()
    extra = cache / "dorado-models" / "only in one"
    extra.mkdir()
    record_cache_use(extra, created=True)
    use_install("two")
    basecall()
    (record,) = (
        path.parent
        for path in cache.glob("installs/*/install-root")
        if path.read_text(encoding="utf-8").strip().endswith(os.path.join("two", "app"))
    )
    (record / "running" / "dorado-models" / "killed.guard").touch()
    basecall()

    uninstall(first)

    assert not extra.exists()
    assert (cache / "dorado-models" / MODEL).is_dir()


@pytest.mark.parametrize("pod5", ["reads.pod5", "fail.pod5"])
def test_3105_a_model_added_by_others_during_a_run_is_not_claimed(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
    pod5: str,
) -> None:
    install = use_install("one")
    by_hand = cache / "dorado-models" / "by hand"
    add = [sys.executable, "-c", f"import os; os.mkdir({str(by_hand)!r})"]
    try:
        basecall(pod5, during=(add, dict(os.environ)))
    except api.CommandFailed:
        assert pod5 == "fail.pod5"

    uninstall(install)

    assert by_hand.is_dir()
    assert not (cache / "dorado-models" / MODEL).exists()


def test_3105_a_failed_download_does_not_claim_a_model_added_later(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    install = use_install("one")
    with pytest.raises(api.CommandFailed):
        basecall("offline.pod5")
    (cache / "dorado-models" / MODEL).mkdir()
    uninstall(install)
    assert (cache / "dorado-models" / MODEL).is_dir()


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs Unix permissions"
)
def test_3105_uninstall_goes_on_when_cached_data_cannot_be_removed(
    cache: Path,
    uninstall: Uninstall,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
) -> None:
    install = use_install("one")
    basecall()
    model = cache / "dorado-models" / MODEL
    (model / "weights.tensor").touch()
    model.chmod(0o500)
    try:
        # uninstall_windows.bat and the desktop app warn and go on after status 1.
        output = uninstall(install, status=0 if uninstall.posix else 1)
        assert (model / "weights.tensor").is_file()
        assert list(cache.glob(f"installs/*/dorado-models/{MODEL}"))
        assert "ould not be removed" in output
        assert install.exists() is not uninstall.posix
    finally:
        model.chmod(0o700)


@pytest.mark.skipif(sys.platform == "win32", reason="uninstall.sh locks")
@pytest.mark.parametrize("locker", ["flock", "lockf", "perl", None])
def test_3105_uninstall_sh_locks_with_what_the_system_has_or_keeps_the_cache(
    tmp_path: Path,
    cache: Path,
    use_install: Callable[[str], Path],
    basecall: Callable[..., None],
    locker: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if locker and not any(Path(d, locker).exists() for d in ("/usr/bin", "/bin")):
        pytest.skip(f"no {locker}")
    uninstall = Uninstall(cache.parents[1], posix=True)
    only_lockers(uninstall, tmp_path / "bin", *([locker] if locker else []))
    marker = tmp_path / "uninstall-lock-attempt"
    if locker:
        _observe_uninstall_lock(uninstall, marker, monkeypatch)
    install = use_install("one")
    basecall()
    with exclusive_lock(cache / "installs" / "records"):
        process = uninstall.start(install)
        if locker:
            _wait_for_lock_attempt(process, marker)
            assert process.poll() is None
            assert (cache / "dorado-models" / MODEL).is_dir()
        else:
            process.wait(timeout=60)
    output, _ = process.communicate(timeout=120)
    assert process.returncode == 0, output
    assert not install.exists()
    assert (cache / "dorado-models" / MODEL).exists() is (locker is None)
