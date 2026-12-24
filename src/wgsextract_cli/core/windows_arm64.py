"""Native Windows ARM64 qualification; never treat Prism as native support."""

import ctypes
import os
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
    """Leave non-images to Windows. A broken .exe or .com is not a script."""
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


def _search_folders(name: str) -> list[Path]:
    """Where CreateProcess looks for ``name``, given without a folder, in order."""
    folders = [Path(sys.executable).parent]
    if loader := getattr(ctypes, "WinDLL", None):
        kernel = loader("kernel32")
        needs_current = kernel.NeedCurrentDirectoryForExePathW
        needs_current.argtypes = (ctypes.c_wchar_p,)
        if needs_current(name):
            folders.append(Path.cwd())
        buffer = ctypes.create_unicode_buffer(32768)
        for query in (kernel.GetSystemDirectoryW, kernel.GetWindowsDirectoryW):
            query.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
            if not query(buffer, len(buffer)):
                raise OSError("Windows system folders are unavailable")
            folders.append(Path(buffer.value))
        folders.insert(-1, folders[-1] / "System")
    entries = (entry.strip('"') for entry in os.get_exec_path())
    return folders + [Path(entry) for entry in entries if entry]


def _program_path(name: str) -> Path:
    """Find the file Windows starts for ``name``.

    CreateProcess adds only .exe to a name, unlike PATHEXT lookups such as
    ``shutil.which``: for ``tool`` those can find a tool.cmd it never starts.
    The answer is absolute, as Windows would search again for a relative one.
    """
    has_extension = bool(PureWindowsPath(name).suffix) or name.endswith(".")
    candidate = name if has_extension else f"{name}.exe"
    if any(separator in name for separator in "\\/:"):
        given, program = Path(name), Path(candidate)
        if not has_extension and program.is_file():
            if not given.is_file():
                return program.absolute()
            # Both spellings exist. Check the sibling as well as the literal file.
            assert_arm64_pe(program)
        return given.absolute()
    for folder in _search_folders(name):
        path = folder / candidate
        if path.is_file():
            return path.absolute()
    raise FileNotFoundError(
        f"Could not find {candidate} to start it. "
        "A script must be named with its extension."
    )


def assert_native_windows_command(command: list[str]) -> str | None:
    """Return the checked Windows ARM64 image for Popen's ``executable``.

    Native tools record argv[0] in output headers, so leave it as supplied.
    Batch files are not application images. Windows needs the script path in
    argv[0] to dispatch the wrapper; it isn't the wrapped tool's argv[0].
    """
    if not command or windows_native_machine() != IMAGE_FILE_MACHINE_ARM64:
        return None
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
    program = _program_path(command[0])
    if program.is_file():
        if _is_script(program):
            command[0] = str(program)
            return None
        assert_arm64_pe(program)
    return str(program)


# The whole argument lists ``sign`` uses; None stands for an option's value.
_EMULATED_OPENSSH: dict[str, tuple[tuple[str | None, ...], ...]] = {
    "ssh": (("-V",),),
    "ssh-keygen": (
        ("-Y", "sign", "-f", None, "-n", None, "--", None),
        ("-Y", "verify", "-f", None, "-I", None, "-n", None, "-s", None),
        ("-Y", "check-novalidate", "-n", None, "-s", None),
    ),
}


def _signs_or_verifies(tool: str, command: list[str]) -> bool:
    """Whether this is an OpenSSH call that ``sign`` makes, which may be emulated.

    Git for Windows ships x64 OpenSSH on ARM64 too, and the ARM64 builds that
    come with Windows can hang when they verify a signature (#1358). These calls
    read a manifest, never genome data, so emulation can't change a result.
    """
    arguments = command[1:]
    return any(
        len(shape) == len(arguments)
        and all(
            word in (None, given) for word, given in zip(shape, arguments, strict=True)
        )
        for shape in _EMULATED_OPENSSH.get(tool, ())
    )


def check_windows_arm64_launch(command: list[str]) -> str | None:
    """Every check a tool needs before it starts, as in
    ``assert_native_windows_command``, which describes the result."""
    if not command:
        return None
    tool = windows_tool_name(command[0])
    if _signs_or_verifies(tool, command):
        return None
    if "org.broadinstitute.hellbender.Main" in command:
        tool = "gatk"
    if reason := unsupported_windows_arm64_tool(tool):
        raise ValueError(reason)
    return assert_native_windows_command(command)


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


def native_windows_python_machine() -> int:
    """Return the common Windows host and Python PE machine, or refuse emulation."""
    host = windows_native_machine()
    image = pe_machine(Path(sys.executable))
    if host != image:
        raise ValueError(f"Python PE machine {image:04X} does not match Windows host")
    return image
