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
    if (legacy_data / "catalogo.sqlite3").is_file() or (legacy_data / OPERATIONS_FILENAME).is_file():
        return legacy
    return local_app_data / APP_NAME
