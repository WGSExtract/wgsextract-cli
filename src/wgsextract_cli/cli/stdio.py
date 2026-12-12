"""Output encoding and terminal capabilities, without setting up run logging."""

import sys
from functools import cache


def configure_stdio_encoding() -> None:
    """Use UTF-8 even for Windows pipes, whose ANSI code page loses log symbols."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            import logging

            logging.debug("Could not reconfigure stdio encoding.", exc_info=True)


_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


@cache
def enable_windows_vt(fd: int) -> bool:
    """Turn on ANSI support for a console, returning false if it refuses."""
    if sys.platform != "win32":
        return False
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_mode = kernel32.GetConsoleMode
    get_mode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    get_mode.restype = wintypes.BOOL
    set_mode = kernel32.SetConsoleMode
    set_mode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    set_mode.restype = wintypes.BOOL
    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return False
    mode = wintypes.DWORD()
    if not get_mode(handle, ctypes.byref(mode)):
        return False
    if mode.value & _ENABLE_VIRTUAL_TERMINAL_PROCESSING:
        return True
    return bool(set_mode(handle, mode.value | _ENABLE_VIRTUAL_TERMINAL_PROCESSING))
