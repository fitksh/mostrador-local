"""Credencial genérica del usuario de Windows que ejecuta Mostral."""

import ctypes
import re
import sys
from ctypes import wintypes

from mostrador.branding import APP_NAME, LEGACY_NAME

CREDENTIAL_TARGET = f"Dulce y Salado/{APP_NAME}/aura-local"
LEGACY_TARGET = f"Dulce y Salado/{LEGACY_NAME}/aura-local"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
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


def read_generic(target: str) -> str | None:
    if sys.platform != "win32":
        raise CredentialError("Este servicio requiere el Administrador de credenciales de Windows.")

    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    read = advapi.CredReadW
    read.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(Credential)))
    read.restype = wintypes.BOOL
    free = advapi.CredFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    credential = ctypes.POINTER(Credential)()
    if not read(target, CRED_TYPE_GENERIC, 0, ctypes.byref(credential)):
        if ctypes.get_last_error() == ERROR_NOT_FOUND:
            return None
        raise CredentialError("No se pudo leer la credencial del puesto en Windows.")
    try:
        record = credential.contents
        raw = ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize)
    finally:
        free(credential)

    try:
        return raw.decode("utf-16-le").removesuffix("\0")
    except UnicodeError:
        raise CredentialError("La credencial del puesto tiene un formato inválido.") from None


def write_generic(target: str, username: str, secret: str) -> None:
    if sys.platform != "win32":
        raise CredentialError("Este servicio requiere el Administrador de credenciales de Windows.")
    raw = secret.encode("utf-16-le")
    if len(raw) > 2560:
        raise CredentialError("La credencial del puesto es demasiado extensa.")
    blob = (wintypes.BYTE * len(raw)).from_buffer_copy(raw)
    record = Credential(
        Type=CRED_TYPE_GENERIC, TargetName=target, UserName=username,
        CredentialBlobSize=len(raw), CredentialBlob=blob, Persist=CRED_PERSIST_LOCAL_MACHINE,
    )
    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    write = advapi.CredWriteW
    write.argtypes = (ctypes.POINTER(Credential), wintypes.DWORD)
    write.restype = wintypes.BOOL
    if not write(ctypes.byref(record), 0):
        raise CredentialError("No se pudo guardar la credencial del puesto en Windows.")


def read_bearer() -> str:
    token = read_generic(CREDENTIAL_TARGET)
    if token is None:
        token = read_generic(LEGACY_TARGET)
    if token is None:
        raise CredentialError("No se pudo leer la credencial del puesto en Windows.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise CredentialError("La credencial del puesto tiene un formato inválido.")
    return token
