"""Firma un lanzamiento revisado. Se ejecuta en el puesto de publicación."""

import argparse
import base64
import json
from getpass import getpass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mostrador.updates import (
    INDEX_NAME, MANIFEST_LIMIT, SIGNATURE_CONTEXT, Release, UpdateError, json_object, staged_file,
)


def sign_release(manifest_path: Path, key: Ed25519PrivateKey, notes: str = "") -> Path:
    with manifest_path.open("rb") as file:
        data = file.read(MANIFEST_LIMIT + 1)
    release = Release.from_manifest(data)
    if not release.matches(manifest_path.parent / release.filename):
        raise UpdateError("El instalador del lanzamiento no coincide con el manifiesto de compilación.")

    manifest = json_object(data)
    if notes:
        manifest["notes"] = notes.strip()
    data = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    Release.from_manifest(data)
    envelope = {
        "manifest": base64.b64encode(data).decode("ascii"),
        "signature": base64.b64encode(key.sign(SIGNATURE_CONTEXT + data)).decode("ascii"),
    }
    output = manifest_path.parent / INDEX_NAME
    with staged_file(output, ".tmp") as file:
        file.write((json.dumps(envelope) + "\n").encode("ascii"))
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    keygen = commands.add_parser("keygen", help="Generar una clave Ed25519 protegida con contraseña.")
    keygen.add_argument("--key", type=Path, required=True)
    sign = commands.add_parser("sign", help="Validar el instalador y generar el índice firmado.")
    sign.add_argument("--key", type=Path, required=True)
    sign.add_argument("--manifest", type=Path, required=True)
    sign.add_argument("--notes", type=Path, help="Archivo de notas UTF-8 de hasta 2000 caracteres.")
    args = parser.parse_args()
    try:
        password = getpass("Contraseña de la clave de firma: ").encode("utf-8")
        if not password:
            raise UpdateError("La clave requiere una contraseña.")
        if args.command == "keygen":
            if password != getpass("Repetí la contraseña: ").encode("utf-8"):
                raise UpdateError("Las contraseñas no coinciden.")
            key = Ed25519PrivateKey.generate()
            with args.key.open("xb") as file:
                file.write(key.private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                    serialization.BestAvailableEncryption(password),
                ))
            print(key.public_key().public_bytes_raw().hex())
        else:
            key = serialization.load_pem_private_key(args.key.read_bytes(), password)
            if not isinstance(key, Ed25519PrivateKey):
                raise UpdateError("Se requiere una clave Ed25519.")
            notes = args.notes.read_text(encoding="utf-8") if args.notes else ""
            print(sign_release(args.manifest, key, notes))
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(1, f"No se pudo preparar la firma. {exc}\n")


if __name__ == "__main__":
    main()
