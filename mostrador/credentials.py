"""Credencial genérica del usuario de Windows que ejecuta Mostral."""

import ctypes
import re
import sys
from ctypes import wintypes

from mostrador.branding import APP_NAME, LEGACY_NAME

CREDENTIAL_TARGET = f"Dulce y Salado/{APP_NAME}/aura-local"
LEGACY_TARGET = f"Dulce y Salado/{LEGACY_NAME}/aura-local"
CRED_TYPE_GENERIC = 1
ERROR_NOT_FOUND = 1168


class CredentialError(ValueError):
    pass


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(wintypes.BYTE)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_bearer() -> str:
    if sys.platform != "win32":
        raise CredentialError("La sincronización requiere el Administrador de credenciales de Windows.")

    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    read = advapi.CredReadW
    read.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(Credential)))
    read.restype = wintypes.BOOL
    free = advapi.CredFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    credential = ctypes.POINTER(Credential)()
    if not read(CREDENTIAL_TARGET, CRED_TYPE_GENERIC, 0, ctypes.byref(credential)):
        if ctypes.get_last_error() != ERROR_NOT_FOUND or not read(
            LEGACY_TARGET, CRED_TYPE_GENERIC, 0, ctypes.byref(credential),
        ):
            raise CredentialError("No se pudo leer la credencial del puesto en Windows.")
    try:
        record = credential.contents
        raw = ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize)
    finally:
        free(credential)

    try:
        token = raw.decode("utf-16-le").removesuffix("\0")
    except UnicodeError:
        raise CredentialError("La credencial del puesto tiene un formato inválido.") from None
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise CredentialError("La credencial del puesto tiene un formato inválido.")
    return token
