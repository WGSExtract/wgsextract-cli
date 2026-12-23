"""Native Windows ARM64 qualification; never treat Prism as native support."""

import ctypes
import os
import shutil
import struct
import sys
from pathlib import Path, PureWindowsPath

IMAGE_FILE_MACHINE_ARM64 = 0xAA64
# Haplogrep 3 and haplocheck align FASTA input with JBWA's foreign JNI kernels.
FASTA_SUFFIXES = (".fasta", ".fa", ".fas", ".fasta.gz", ".fa.gz")


def windows_tool_name(program: str) -> str:
    """The tool ``program`` names: ``C:\\x\\GATK.cmd`` is ``gatk``."""
    return PureWindowsPath(program).stem.lower()


def _is_script(path: Path) -> bool:
    """Whether ``path`` holds no program image, whatever its name says. Windows
    gives such a file to its own interpreter. A broken .exe is not a script."""
    if path.suffix.lower() in (".exe", ".com"):
        return False
    with path.open("rb") as stream:
        return stream.read(2) != b"MZ"


def windows_native_machine() -> int | None:
    """Query the OS architecture, including from an emulated Python process."""
    if sys.platform != "win32":
        return None
    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        if os.name == "nt":
            raise OSError("Windows native architecture query is unavailable")
        return None
    kernel = loader("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = ()
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    query = kernel.IsWow64Process2
    query.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ushort),
        ctypes.POINTER(ctypes.c_ushort),
    ]
    query.restype = ctypes.c_int
    process = ctypes.c_ushort()
    native = ctypes.c_ushort()
    if not query(
        kernel.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)
    ):
        raise OSError(
            "IsWow64Process2 could not determine the native Windows architecture"
        )
    return int(native.value)


def unsupported_windows_arm64_tool(tool: str) -> str | None:
    if tool not in ("gatk", "deepvariant", "run_deepvariant"):
        return None
    if windows_native_machine() != IMAGE_FILE_MACHINE_ARM64:
        return None
    if tool == "gatk":
        return (
            "Java GATK is not supported on native Windows ARM64 (win-arm64): "
            "the pinned GKL PairHMM and Smith-Waterman kernels are x86-only. "
            "Java fallback, Prism and ARM64EC are not supported. "
            "Install native Rust rgatk (`wgsextract tools install rgatk`) or "
            "use `call small` with native bcftools."
        )
    return (
        "DeepVariant is not supported on native Windows ARM64 (win-arm64): "
        "no qualified native toolchain is available. "
        "Prism, WSL and x86 containers are not supported. "
        "Use `call small` or `call small --variants indel` with native bcftools."
    )


def pe_machine(path: Path) -> int:
    """Read only the PE headers; reject malformed/truncated files."""
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError(f"{path}: missing DOS header")
        offset = struct.unpack_from("<I", header, 60)[0]
        if offset < 64:
            raise ValueError(f"{path}: invalid PE offset")
        stream.seek(offset)
        coff = stream.read(24)
        if len(coff) != 24 or coff[:4] != b"PE\0\0":
            raise ValueError(f"{path}: missing PE/COFF header")
        return int(struct.unpack_from("<H", coff, 4)[0])


def assert_arm64_pe(path: Path) -> None:
    machine = pe_machine(path)
    if machine != IMAGE_FILE_MACHINE_ARM64:
        raise ValueError(
            f"{path}: PE machine 0x{machine:04X}; native ARM64 requires 0xAA64 "
            "(x64/ARM64EC/ARM64X are not accepted)"
        )


def assert_native_windows_command(command: list[str]) -> None:
    if not command or windows_native_machine() != IMAGE_FILE_MACHINE_ARM64:
        return
    assert_native_windows_python()
    names = [
        argument.replace("\\", "/").rsplit("/", 1)[-1].lower() for argument in command
    ]
    if any(name in ("haplogrep3.jar", "haplocheck.jar") for name in names) and any(
        name.endswith(FASTA_SUFFIXES) or name.startswith("--write-fasta")
        for name in names
    ):
        raise ValueError(
            "Haplogrep and haplocheck FASTA input is not supported on native "
            "Windows ARM64: the bundled JBWA JNI kernels are not qualified. Use "
            "VCF input."
        )
    tool = windows_tool_name(command[0])
    if tool in ("wsl", "wslhost", "bash", "sh", "docker"):
        raise ValueError(
            "Native Windows ARM64 does not support WSL, Unix compatibility shells "
            "or containers as tool substitutes"
        )
    if tool == "pixi" and command[1:2] == ["run"]:
        raise ValueError(
            "Native Windows ARM64 requires tools from the active ARM64 environment "
            "or direct native executable paths; cross-environment Pixi wrappers "
            "are not qualified"
        )
    executable = Path(shutil.which(command[0]) or command[0])
    if executable.is_file() and not _is_script(executable):
        assert_arm64_pe(executable)


def assert_native_windows_python() -> None:
    if sys.platform != "win32" or windows_native_machine() != IMAGE_FILE_MACHINE_ARM64:
        return
    try:
        assert_arm64_pe(Path(sys.executable))
    except (OSError, ValueError) as error:
        raise ValueError(
            "Native Windows ARM64 requires an ARM64 Python interpreter; "
            "Prism-emulated Python is not supported"
        ) from error
