"""Nombre del producto y rutas de los perfiles de Windows."""

from pathlib import Path


APP_NAME = "Mostral"
LEGACY_NAME = "Mostrador Local"
APP_EXE = f"{APP_NAME}.exe"
LEGACY_EXE = "MostradorLocal.exe"
OPERATIONS_FILENAME = "operativa.sqlite3"


def profile_directory(local_app_data: Path) -> Path:
    legacy = local_app_data / LEGACY_NAME
    legacy_data = legacy / "datos"
    # Mantener el mismo puesto aunque se reemplace o se borre su caché.
    if any((legacy_data / name).is_file() for name in ("catalogo.sqlite3", OPERATIONS_FILENAME, "operativa.existe")):
        return legacy
    return local_app_data / APP_NAME
