"""Registro local del actualizador, sin secretos, para revisar descargas e instalaciones."""

import os
from datetime import datetime
from pathlib import Path

LOG_NAME = "actualizacion.log"
LOG_LIMIT = 512 * 1024


def record(directory: Path, message: str) -> None:
    """Agrega una línea fechada; un fallo al registrar nunca interrumpe la actualización."""
    path = directory / LOG_NAME
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {' '.join(message.split())}\n"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size + len(line) > LOG_LIMIT:
                os.replace(path, path.with_name(LOG_NAME + ".1"))
        except FileNotFoundError:
            pass
        with path.open("a", encoding="utf-8") as log:
            log.write(line)
    except OSError:
        pass


def describe(exc: BaseException) -> str:
    """Detalle útil de la causa, sin rutas de usuario largas fuera del propio error de Windows."""
    cause = exc.__cause__ or exc.__context__
    text = f"{type(exc).__name__}: {exc}"
    if cause is not None:
        text += f" | causa {type(cause).__name__}: {cause}"
    return text
