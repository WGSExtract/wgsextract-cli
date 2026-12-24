"""Build the standalone MinGW research caller from local, pinned archives."""

import argparse
import hashlib
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT_SHA = "a66c61c564752faf58fba086d0ff971124d4c6cfa66555b0ef0746003e341d9b"
SSW_SHA = "b294c0cb6f0f3d578db11b4112a88b20583b9d4190b0a9cf04d83bb6a8704d9a"


def native_version(cmake: Path) -> str:
    """Use the package version for standalone builds too."""
    source = cmake.read_text(encoding="utf-8")
    match = re.search(
        r"^set\(WGSE_DEEPVARIANT_VERSION ([0-9]+\.[0-9]+\.[0-9]+)\)$",
        source,
        re.MULTILINE,
    )
    if match is None:
        raise ValueError(f"Missing WGSE_DEEPVARIANT_VERSION in {cmake}")
    return match[1]


def extract(archive: Path, sha: str, dest: Path) -> None:
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
            raise ValueError(f"Unexpected archive: {archive}")
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            # Upstream includes development symlinks, not build inputs.
            if member.isfile():
                member.name = member.name.split("/", 1)[1]
                source.extract(member, dest, filter="data")


def stage_imports(image: Path, objdump: Path, dirs: list[Path]) -> None:
    """Keep DLL selection local to the executables, including the ploidy check."""
    queue = [image]
    seen: set[str] = set()
    while queue:
        path = queue.pop()
        if path.name.lower() in seen:
            continue
        seen.add(path.name.lower())
        imports = subprocess.check_output(
            [objdump, "-p", path], text=True, errors="replace"
        )
        for name in re.findall(r"DLL Name:\s*(\S+)", imports, re.I):
            for directory in dirs:
                src = directory / name
                if src.is_file():
                    dst = image.parent / name
                    if not dst.exists():
                        shutil.copyfile(src, dst)
                    queue.append(dst)
                    break


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("port", "ssw", "patch", "prefix", "ort", "out"):
        parser.add_argument(f"--{arg}", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--force-generic", action="store_true")
    args = parser.parse_args()
    prefix, ort, out = (p.resolve() for p in (args.prefix, args.ort, args.out))
    src, build, ssw = out / "source", out / "build", out / "ssw"
    out.mkdir(parents=True)
    extract(args.port, PORT_SHA, src)
    extract(args.ssw, SSW_SHA, ssw)
    for group in (HERE.parent / "patches", HERE / "patches"):
        for patch in sorted(group.glob("*.patch")):
            patch_flags = ["--fuzz=0"] if group.parent == HERE else []
            subprocess.run(
                [
                    args.patch.resolve(),
                    "-p1",
                    "--batch",
                    "--forward",
                    *patch_flags,
                    "-i",
                    patch,
                ],
                cwd=src,
                check=True,
            )
    tools = prefix / "bin"
    clang = (tools / "clang++.exe").exists()
    cc, cxx = ("clang", "clang++") if clang else ("gcc", "g++")
    utils = "llvm-" if clang else ""
    ninja = tools / "ninja.exe"
    flags = "" if clang else "-Wa,-mbig-obj"
    if args.force_generic:
        flags += " -DWGSE_TEST_NO_FMA"
    subprocess.run(
        [
            tools / "cmake.exe",
            "-G",
            "Ninja",
            "-S",
            src,
            "-B",
            build,
            f"-DCMAKE_MAKE_PROGRAM={ninja.as_posix()}",
            f"-DCMAKE_C_COMPILER={tools.as_posix()}/{cc}.exe",
            f"-DCMAKE_CXX_COMPILER={tools.as_posix()}/{cxx}.exe",
            f"-DCMAKE_AR={tools.as_posix()}/{utils}ar.exe",
            f"-DCMAKE_RANLIB={tools.as_posix()}/{utils}ranlib.exe",
            f"-DCMAKE_RC_COMPILER={tools.as_posix()}/windres.exe",
            f"-DCMAKE_PREFIX_PATH={prefix.as_posix()}",
            f"-DHTSLIB_LIBRARY={prefix.as_posix()}/lib/libhts.dll.a",
            f"-DWGSE_ORT_ROOT={ort.as_posix()}",
            f"-DWGSE_WINDOWS_DENSE_TEST={HERE.as_posix()}/dense_test.cc",
            f"-DFETCHCONTENT_SOURCE_DIR_LIBSSW={ssw.as_posix()}",
            f"-DCMAKE_CXX_FLAGS={flags}",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_CXX_FLAGS_RELEASE=-O2 -DNDEBUG",
            "-DBUILD_TESTING=OFF",
            f"-DDV_VERSION={native_version(HERE.parent / 'CMakeLists.txt')}",
            "-DDV_SOURCE_ID=0b7b9c57+wgse-windows-research",
        ],
        check=True,
    )
    for target in ("wgse_ploidy_test", "wgse_windows_dense_test", "deepvariant"):
        subprocess.run([ninja, "-C", build, f"-j{args.jobs}", target], check=True)
        image = build / "bin" / f"{target}.exe"
        stage_imports(image, tools / f"{utils}objdump.exe", [ort / "lib", tools])
    subprocess.run([build / "bin/deepvariant.exe", "--version"], check=True)


if __name__ == "__main__":
    main()
