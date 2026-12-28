"""Checks for the installed tools and reference inputs CI prepares."""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_reference_store import ReferenceStore, fingerprint, hs38_pin  # noqa: E402
from scripts.reference_store_paths import is_store_library  # noqa: E402


def run_host_probe(
    command: list[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Bound the launcher wait even if a descendant retains its output handle."""
    with tempfile.TemporaryFile() as output:
        try:
            # No pipes: run kills/reaps the launcher on timeout without draining
            # a pipe until its descendants close their inherited output handles.
            subprocess.run(
                command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=True,
                timeout=timeout,
            )
        except subprocess.CalledProcessError as error:
            output.seek(0)
            error.stderr = (
                output.read().decode("utf-8", errors="replace") or error.stderr
            )
            raise
        output.seek(0)
        return output.read().decode("utf-8", errors="replace")


def validate_npm_dependencies(root: Path, entry: str) -> None:
    """Check an installed npm tree and one entry file against its lock, offline."""
    folder = root.as_posix()
    lock = root / "package-lock.json"
    installed = root / "node_modules/.package-lock.json"
    remedy = (
        f"run npm --prefix {folder} ci --ignore-scripts or let hosted CI cover this SHA"
    )
    if (
        not lock.is_file()
        or not installed.is_file()
        or not (root / "node_modules" / entry).is_file()
    ):
        raise ValueError(f"Missing {folder}/node_modules/{entry}; {remedy}")
    expected = json.loads(lock.read_text(encoding="utf-8"))["packages"]
    actual = json.loads(installed.read_text(encoding="utf-8"))["packages"]
    # npm omits optional binaries for other platforms from its installed lock.
    required = {
        name for name, item in expected.items() if name and not item.get("optional")
    }
    package = f"node_modules/{entry.split('/')[0]}"
    for name in sorted(required | actual.keys() | {package}):
        if (
            name not in expected
            or name not in actual
            or not (root / name / "package.json").is_file()
            or any(
                actual[name].get(key) != expected[name][key]
                for key in ("version", "integrity")
            )
        ):
            raise ValueError(f"Missing or stale {folder}/{name}; {remedy}")


def validate_site_dependencies() -> None:
    """Check the local Learn renderer's packages."""
    validate_npm_dependencies(Path("gui/next"), "vite/dist/node/index.js")


def validate_host_prerequisites(*, reference: bool = False) -> None:
    """Report host gaps together, without installing tools or using the network."""
    gaps = []
    if sys.platform == "win32":
        bash = shutil.which("bash")
        try:
            shell_os = (
                run_host_probe(
                    [bash, "--noprofile", "--norc", "-c", 'printf %s "$OSTYPE"'],
                    timeout=10,
                ).strip()
                if bash
                else ""
            )
            # Current Git for Windows builds can report cygwin, not msys.
            if not shell_os.startswith(("msys", "cygwin")):
                raise ValueError(f"found {shell_os or 'no bash'}")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            gaps.append(
                "Git Bash (or another native MSYS2/Cygwin bash), not the WSL "
                f"launcher, is required ({error}); install Git for Windows "
                "explicitly and put its Git\\bin directory on the certification "
                "session PATH (including SSH sessions)"
            )
        pwsh = shutil.which("pwsh")
        try:
            version = (
                run_host_probe(
                    [
                        pwsh,
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "$PSVersionTable.PSVersion.ToString()",
                    ],
                    timeout=30,
                ).strip()
                if pwsh
                else ""
            )
            if not re.fullmatch(r"7\.\d+\.\d+(?:[-+].*)?", version):
                raise ValueError(f"found {version or 'no pwsh'}")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            gaps.append(
                f"PowerShell 7.x (pwsh) is required ({error}); install PowerShell 7 "
                "explicitly and put pwsh on the certification session PATH; "
                "Windows PowerShell 5.1 is not a substitute"
            )
    try:
        run_host_probe(
            [
                "pixi",
                "run",
                "--locked",
                "--no-install",
                "-e",
                "dev",
                "go",
                "list",
                "-mod=readonly",
                "-deps",
                "-test",
                "./...",
            ],
            cwd=Path.cwd() / "daemon",
            # Load test dependencies without editing go.mod/go.sum or using a
            # parent workspace. Go may maintain/extract its own cached archives.
            # Match offline daemon builds; go.sum verifies source zips, not sumdb.
            env={
                **os.environ,
                "GOPROXY": "off",
                "GONOPROXY": "none",
                "GOSUMDB": "off",
                "GOTOOLCHAIN": "local",
                "GOFLAGS": "-mod=readonly",
                "GOWORK": "off",
            },
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as error:
        detail = (
            error.stderr.strip()
            if isinstance(error, subprocess.CalledProcessError) and error.stderr
            else str(error)
        )
        gaps.append(
            f"Offline daemon Go module cache / locked dev Go is not ready: {detail}; "
            "run pixi install --locked -e dev in this checkout, then explicitly "
            "allow network access and run `cd daemon; "
            "pixi run --no-install -e dev go mod download` "
            "with GOPROXY/GOSUMDB unset or configured for downloads"
        )
    if reference:
        try:
            validate_reference()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            gaps.append(str(error))
    if gaps:
        raise ValueError(
            "Certification host prerequisites missing:\n- " + "\n- ".join(gaps)
        )


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return digest_stream(stream)


def digest_stream(stream: IO[bytes]) -> str:
    value = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        value.update(chunk)
    return value.hexdigest()


def check_wheel(
    prefix: Path, distribution: importlib.metadata.Distribution, package: dict[str, Any]
) -> None:
    expected = package.get("sha256")
    if not expected or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise ValueError(
            f"{package['name']}: pinned wheel SHA-256 is missing from pixi list; "
            f"use CI's Pixi version and run just certify-setup -e {prefix.name}"
        )
    wheel = Path("out/certify/inputs/wheels") / f"{expected}.whl"
    if not wheel.is_file() or digest(wheel) != expected:
        raise ValueError(
            f"{package['name']}: retain the pinned wheel at {wheel} before certification; "
            f"missing or corrupt wheel archive; run just certify-setup -e {prefix.name}"
        )
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            path = Path(member.filename)
            if member.is_dir():
                continue
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Invalid pinned wheel member")
            if path.name in {"RECORD", "INSTALLER"} and path.parent.name.endswith(
                ".dist-info"
            ):
                continue
            if path.parts[0].endswith(".data"):
                kind = path.parts[1]
                relative = Path(*path.parts[2:])
                if kind in {"purelib", "platlib"}:
                    target = Path(str(distribution.locate_file(str(relative))))
                elif kind == "scripts":
                    target = (
                        prefix
                        / ("Scripts" if sys.platform == "win32" else "bin")
                        / relative
                    )
                elif kind == "data":
                    target = prefix / relative
                else:
                    raise ValueError(
                        f"Unprovable pinned wheel installation scheme: {kind}"
                    )
            else:
                target = Path(str(distribution.locate_file(member.filename)))
            if not target.is_file():
                raise ValueError(
                    f"{package['name']}: pinned wheel file missing: {member.filename}"
                )
            with archive.open(member) as source:
                expected_bytes = source.read()
            installed_bytes = target.read_bytes()
            if expected_bytes.startswith((b"#!python\n", b"#!pythonw\n")):
                expected_bytes = expected_bytes.partition(b"\n")[2]
                installed_bytes = installed_bytes.partition(b"\n")[2]
            if expected_bytes != installed_bytes:
                raise ValueError(
                    f"{package['name']}: installed file differs from pinned wheel: {member.filename}"
                )


def check_packages(prefix: Path, packages: list[dict[str, Any]]) -> None:
    """Compare installed records with Pixi's locked package identities."""
    records = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (prefix / "conda-meta").glob("*.json")
    ]
    installed = {record["name"]: record for record in records}
    sites = [prefix / "Lib/site-packages", *prefix.glob("lib/python*/site-packages")]

    def normalize(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    distributions = {
        normalize(dist.metadata["Name"]): dist
        for dist in importlib.metadata.distributions(path=[str(site) for site in sites])
    }
    for package in packages:
        name = package["name"]
        if package["kind"] == "conda":
            record = installed.get(name, {})
            if any(
                package.get(key) != record.get(key)
                for key in ("version", "build", "url", "sha256")
            ) or not package.get("sha256"):
                raise ValueError(f"{prefix.name}: {name} differs from pixi.lock")
        else:
            dist = distributions.get(normalize(name))
            if dist is None:
                raise ValueError(f"{prefix.name}: missing locked Python package {name}")
            if package.get("version") is None:
                direct = json.loads(dist.read_text("direct_url.json") or "{}")
                if (
                    not direct.get("dir_info", {}).get("editable")
                    or direct.get("url") != Path.cwd().as_uri()
                ):
                    raise ValueError(f"{name}: editable checkout provenance missing")
                continue
            if dist.version != package["version"]:
                raise ValueError(f"{prefix.name}: stale Python package {name}")
            check_wheel(prefix, dist, package)
            record_text = dist.read_text("RECORD")
            if not record_text:
                raise ValueError(f"{name}: installed wheel integrity record missing")
            for file, encoded, _size in csv.reader(record_text.splitlines()):
                if not encoded:
                    continue
                algorithm, value = encoded.split("=", 1)
                if algorithm != "sha256":
                    raise ValueError(f"{name}: unsupported installed wheel digest")
                expected = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
                installed_file = Path(str(dist.locate_file(file)))
                if (
                    not installed_file.is_file()
                    or bytes.fromhex(digest(installed_file)) != expected
                ):
                    raise ValueError(f"{name}: installed wheel file changed: {file}")


def require_environment(name: str) -> None:
    prefix = Path(".pixi/envs") / name
    if not (prefix / "conda-meta/pixi").is_file():
        raise ValueError(
            f"Missing CI environment: {prefix}; run pixi install --locked -e {name}, "
            f"then just certify-setup -e {name}"
        )


def locked_packages(name: str) -> list[dict[str, Any]]:
    require_environment(name)
    packages: list[dict[str, Any]] = json.loads(
        subprocess.check_output(
            ["pixi", "list", "--locked", "--json", "-e", name],
            text=True,
            encoding="utf-8",
        )
    )
    return packages


def validate_environments(environments: list[str]) -> None:
    for name in environments:
        prefix = Path(".pixi/envs") / name
        packages = locked_packages(name)
        check_packages(prefix, packages)
        print(f"Verified locked installed packages: {name}", flush=True)


def validate_bootstrap(
    root: Path,
    archive_name: str,
    expected: str,
    *,
    digest_file: Callable[[Path], str] = digest,
) -> None:
    archive = root / archive_name
    if not archive.is_file() or digest_file(archive) != expected:
        raise ValueError(
            f"Prepared reference bootstrap archive is missing or not pinned: {archive}; "
            "in this exact-head worktree, run just certify-setup --link-reference "
            "to link an already verified shared library offline, or "
            "just certify-setup --reference to prepare and link it; "
            "a shared archive alone does not prepare this worktree's reference link"
        )
    with tarfile.open(archive, "r:gz") as stream:
        checked = 0
        for member in stream:
            if not member.isfile():
                continue
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Invalid reference bootstrap member")
            if "__MACOSX" in relative.parts or relative.name.startswith("._"):
                continue
            if relative.parts[0] == "reference":
                relative = Path(*relative.parts[1:])
            if relative.parts[0] == "genomes" and relative.suffix in {
                ".dict",
                ".fai",
                ".gzi",
            }:
                # CI regenerates these from its pinned FASTA; dictionary UR
                # fields contain machine-specific absolute paths.
                continue
            source = stream.extractfile(member)
            if source is None:
                raise ValueError("Unreadable reference bootstrap member")
            destination = root / relative
            expected_digest = digest_stream(source)
            if not destination.is_file() or digest_file(destination) != expected_digest:
                raise ValueError(
                    f"Prepared reference input differs from bootstrap: {destination}; "
                    "move the conflicting file aside, then run just certify-setup --reference"
                )
            checked += 1
    if not checked:
        raise ValueError("Reference bootstrap contains no files")


_FASTA_SEQ_BYTES = bytes(range(0x21, 0x7F))
_FASTA_FAST_LF_BYTES = bytes(b for b in range(0x21, 0x7F) if b != ord(">")) + b"\n"
_FASTA_FAST_CRLF_BYTES = _FASTA_FAST_LF_BYTES + b"\r"


def expected_bgzf_fasta_indexes(fasta: Path) -> tuple[bytes, bytes]:
    """Compute the exact ``.fai`` and ``.gzi`` bytes for a BGZF-compressed FASTA."""
    gzi_entries: list[tuple[int, int]] = []
    fai_records: list[bytes] = []
    comp_off = 0
    uncomp_off = 0
    name: bytes | None = None
    seq_len = 0
    seq_offset = 0
    line_blen = 0
    line_len = 0
    line_eol = b""
    file_eol = b""
    saw_short = False
    offset = 0
    carry = b""

    def flush_record() -> None:
        if name is not None:
            if seq_len == 0:
                raise ValueError(
                    f"Empty FASTA sequence record {name.decode('ascii')} in {fasta}"
                )
            fai_records.append(
                f"{name.decode('ascii')}\t{seq_len}\t{seq_offset}\t"
                f"{line_blen}\t{line_len}\n".encode("ascii")
            )

    def feed_line(line: bytes) -> None:
        nonlocal name, seq_len, seq_offset, line_blen, line_len
        nonlocal line_eol, file_eol, saw_short, offset
        llen = len(line)
        if line.endswith(b"\r\n"):
            eol = b"\r\n"
            body = line[:-2]
        elif line.endswith(b"\n"):
            eol = b"\n"
            body = line[:-1]
        else:
            eol = b""
            body = line
        if eol:
            if not file_eol:
                file_eol = eol
            elif eol != file_eol:
                raise ValueError(f"Inconsistent FASTA line endings in {fasta}")
        if body.startswith(b">"):
            if b"\r" in body:
                raise ValueError(f"Invalid carriage return in FASTA header: {fasta}")
            flush_record()
            tokens = body[1:].split(None, 1)
            if not tokens:
                raise ValueError(f"Empty FASTA sequence name in {fasta}")
            try:
                tokens[0].decode("ascii")
            except UnicodeDecodeError as error:
                raise ValueError(f"Non-ASCII FASTA sequence name in {fasta}") from error
            name = tokens[0]
            seq_len = 0
            seq_offset = offset + llen
            line_blen = 0
            line_len = 0
            line_eol = b""
            saw_short = False
        else:
            if name is None:
                raise ValueError(f"FASTA sequence data before header in {fasta}")
            blen = len(body)
            if blen == 0 or body.translate(None, _FASTA_SEQ_BYTES):
                raise ValueError(
                    f"Invalid FASTA sequence line in {name.decode('ascii')}: {fasta}"
                )
            if saw_short:
                raise ValueError(
                    f"Short FASTA sequence line before end of record "
                    f"{name.decode('ascii')}: {fasta}"
                )
            if line_len == 0:
                line_blen = blen
                line_eol = eol
                if eol:
                    line_len = llen
                else:
                    line_len = blen + 1
                    saw_short = True
            else:
                if blen > line_blen:
                    raise ValueError(
                        f"Inconsistent FASTA line width in "
                        f"{name.decode('ascii')}: {fasta}"
                    )
                if blen < line_blen or not eol:
                    saw_short = True
            seq_len += blen
        offset += llen

    with fasta.open("rb") as stream:
        while True:
            header = stream.read(12)
            if not header:
                break
            if len(header) < 12 or header[:4] != b"\x1f\x8b\x08\x04":
                raise ValueError(f"Not a BGZF FASTA: {fasta}")
            xlen = struct.unpack("<H", header[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) != xlen:
                raise ValueError(f"Truncated BGZF extra header: {fasta}")
            bsize: int | None = None
            pos = 0
            while pos + 4 <= xlen:
                si1 = extra[pos]
                si2 = extra[pos + 1]
                slen = struct.unpack("<H", extra[pos + 2 : pos + 4])[0]
                if si1 == 66 and si2 == 67 and slen == 2 and pos + 6 <= xlen:
                    bsize = struct.unpack("<H", extra[pos + 4 : pos + 6])[0]
                    break
                pos += 4 + slen
            if bsize is None:
                raise ValueError(f"Missing BGZF BC subfield: {fasta}")
            block_size = bsize + 1
            body_len = block_size - 12 - xlen
            if body_len < 8:
                raise ValueError(f"Invalid BGZF block size: {fasta}")
            body = stream.read(body_len)
            if len(body) != body_len:
                raise ValueError(f"Truncated BGZF block: {fasta}")
            crc_expected, isize = struct.unpack("<II", body[-8:])
            try:
                chunk = zlib.decompress(body[:-8], -zlib.MAX_WBITS)
            except zlib.error as error:
                raise ValueError(f"Corrupt BGZF deflate stream: {fasta}") from error
            if len(chunk) != isize or (zlib.crc32(chunk) & 0xFFFFFFFF) != crc_expected:
                raise ValueError(f"Corrupt BGZF block checksum or size: {fasta}")
            if isize > 0 and comp_off > 0:
                gzi_entries.append((comp_off, uncomp_off))
            comp_off += block_size
            uncomp_off += isize
            if not chunk:
                continue
            data = carry + chunk
            last_nl = data.rfind(b"\n")
            if last_nl == -1:
                carry = data
                continue
            complete = data[: last_nl + 1]
            carry = data[last_nl + 1 :]
            if (
                name is not None
                and line_len > 0
                and not saw_short
                and len(complete) % line_len == 0
            ):
                n_lines = len(complete) // line_len
                if (
                    line_eol == b"\n"
                    and complete.count(b"\n") == n_lines
                    and complete[line_blen::line_len] == b"\n" * n_lines
                    and not complete.translate(None, _FASTA_FAST_LF_BYTES)
                ) or (
                    line_eol == b"\r\n"
                    and complete.count(b"\n") == n_lines
                    and complete.count(b"\r") == n_lines
                    and complete[line_blen::line_len] == b"\r" * n_lines
                    and complete[line_blen + 1 :: line_len] == b"\n" * n_lines
                    and not complete.translate(None, _FASTA_FAST_CRLF_BYTES)
                ):
                    seq_len += n_lines * line_blen
                    offset += len(complete)
                    continue
            for raw_line in complete.split(b"\n")[:-1]:
                feed_line(raw_line + b"\n")

    if carry:
        feed_line(carry)
    flush_record()
    if not fai_records:
        raise ValueError(f"No FASTA sequences found in {fasta}")
    fai = b"".join(fai_records)
    gzi = struct.pack("<Q", len(gzi_entries)) + b"".join(
        struct.pack("<QQ", comp, uncomp) for comp, uncomp in gzi_entries
    )
    return fai, gzi


def check_reference_bytes(
    root: Path, retained: Path, *, shared: bool = False
) -> dict[Path, list[int]]:
    from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME, BOOTSTRAP_SHA256
    from wgsextract_cli.core.microarray.targets import HG19_TO_HG38_CHAIN

    files: dict[Path, list[int]] = {}

    def capture(path: Path) -> None:
        current = fingerprint(path, retained)
        if files.setdefault(path, current) != current:
            raise ValueError(f"Reference input changed during verification: {path}")

    def digest_file(path: Path) -> str:
        if shared:
            capture(path)
        value = digest(path)
        if shared:
            capture(path)
        return value

    name, expected = hs38_pin()
    genomes = root / "genomes"
    validate_bootstrap(
        root,
        str(retained / BOOTSTRAP_FILENAME),
        BOOTSTRAP_SHA256,
        digest_file=digest_file,
    )
    chain = root / HG19_TO_HG38_CHAIN.name
    if not chain.is_file() or digest_file(chain) != HG19_TO_HG38_CHAIN.sha256:
        raise ValueError(
            f"Prepared pinned hg19-to-hg38 chain is missing or corrupt: {chain}; "
            "run just certify-setup --reference"
        )
    candidates = [genomes / name] if shared else genomes.rglob(name)
    fasta = next(
        (
            path
            for path in candidates
            if path.is_file() and digest_file(path) == expected
        ),
        None,
    )
    if fasta is None:
        raise ValueError(
            f"Prepared pinned hs38 reference is missing or corrupt in {genomes}; "
            f"move any existing {name} FASTA and its indexes aside, "
            "then run just certify-setup --reference to obtain the pinned copy"
        )
    if shared:
        expected_fai, expected_gzi = expected_bgzf_fasta_indexes(fasta)
        capture(fasta)
        for suffix, expected_index in (("fai", expected_fai), ("gzi", expected_gzi)):
            index = genomes / f"{name}.{suffix}"
            if not index.is_file():
                raise ValueError(
                    f"Shared pinned hs38 FASTA index is missing or empty: {index}"
                )
            capture(index)
            with index.open("rb") as stream:
                actual = stream.read(len(expected_index) + 1)
            capture(index)
            if not actual or actual != expected_index:
                raise ValueError(
                    "Shared pinned hs38 FASTA index is corrupt or does not match "
                    f"verified FASTA: {index}"
                )
    return files


def validate_reference(*, lock_timeout: float = 120) -> None:
    checkout = Path.cwd()
    store = ReferenceStore.for_checkout(checkout)
    root = checkout / "reference"
    resolved = root.resolve()
    if is_store_library(resolved, store.store):
        if resolved != store.library or not store.ensure_verified(
            lock_timeout=lock_timeout
        ):
            raise ValueError(
                f"Shared certification reference is unverified or out of date: {root}; "
                "see the shared reference recovery steps in docs/ci_routing.md"
            )
    else:
        check_reference_bytes(root, checkout / "out/certify/inputs")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", action="store_true", required=True)
    parser.parse_args()
    validate_reference()
