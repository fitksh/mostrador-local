"""Arranque de procesos externos desde Mostral empaquetado."""

import ctypes
import subprocess
import sys
from ctypes import wintypes
from threading import Lock


_launch_lock = Lock()


def start_external_process(args, **options) -> subprocess.Popen:
    bundle = getattr(sys, "_MEIPASS", None)
    if sys.platform != "win32" or not bundle:
        return subprocess.Popen(args, **options)

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    set_dll_directory = kernel.SetDllDirectoryW
    set_dll_directory.argtypes = [wintypes.LPCWSTR]
    with _launch_lock:
        # Los programas externos necesitan sus propias DLL, no las de PyInstaller.
        if not set_dll_directory(None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return subprocess.Popen(args, **options)
        finally:
            set_dll_directory(bundle)
