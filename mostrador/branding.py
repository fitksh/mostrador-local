"""Nombre del producto y rutas de los perfiles de Windows."""

from pathlib import Path


APP_NAME = "Mostral"
LEGACY_NAME = "Mostrador Local"
APP_EXE = f"{APP_NAME}.exe"
LEGACY_EXE = "MostradorLocal.exe"


def profile_directory(local_app_data: Path) -> Path:
    legacy = local_app_data / LEGACY_NAME
    # Las versiones que pueden recuperarse tras un fallo siguen usando este SQLite.
    if (legacy / "datos" / "catalogo.sqlite3").is_file():
        return legacy
    return local_app_data / APP_NAME
