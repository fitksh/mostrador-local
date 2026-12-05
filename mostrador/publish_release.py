"""Prepare and promote a Mostral release from the protected GitHub workflow."""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from mostrador.release_signing import sign_release
from mostrador.updates import (
    INDEX_LIMIT, INDEX_NAME, INSTALL_MODE, PAGES_URL, PRODUCTION_CHANNEL_PATH, PRODUCTION_PUBLIC_KEY,
    Release, UpdateError, verify_signed_index, version_key,
)


def command(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True, encoding="utf-8").strip()


def canonical_filename(tag):
    if not tag.startswith("v"):
        raise UpdateError("Usá una etiqueta estable con el formato vMAJOR.MINOR.PATCH.")
    version_key(tag[1:])
    return f"Mostral-{tag[1:]}-windows-x64.exe"


def release_record(tag):
    repo = os.environ["GH_REPO"]
    pages = json.loads(command("gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"))
    return next((release for page in pages for release in page if release["tag_name"] == tag), None)


def download_release(tag, folder):
    command("gh", "release", "download", tag, "--dir", str(folder), "--pattern", "manifest.json",
            "--pattern", canonical_filename(tag))


def read_package(folder, tag, commit):
    manifest_path = folder / "manifest.json"
    data = manifest_path.read_bytes()
    release = Release.from_manifest(data)
    manifest = json.loads(data)
    if (manifest["tag"] != tag or manifest["commit"] != commit or release.filename != canonical_filename(tag)
            or release.install_mode != INSTALL_MODE or not release.matches(folder / release.filename)):
        raise UpdateError("El paquete no coincide con el commit, la etiqueta o el instalador esperado.")
    return release, manifest


def trusted_commit(tag):
    canonical_filename(tag)
    tag_ref = f"refs/tags/{tag}"
    tags = command("git", "tag", "--list", tag)
    commit = command("git", "rev-parse", f"{tag_ref}^{{commit}}" if tags else "HEAD")
    subprocess.run(["git", "merge-base", "--is-ancestor", commit, os.environ["GITHUB_SHA"]], check=True)
    return commit


def write_outputs(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            output.write(f"{name}={value}\n")


def prepare(tag, makensis):
    commit = trusted_commit(tag)
    folder = Path("dist/releases") / tag
    record = release_record(tag)
    if record and record["prerelease"]:
        raise UpdateError("La etiqueta corresponde a un lanzamiento de prueba.")
    if record and not record["draft"]:
        download_release(tag, folder)
    else:
        if not command("git", "tag", "--list", tag):
            command("git", "tag", tag, commit)
        command("git", "switch", "--detach", commit)
        subprocess.run([sys.executable, "packaging/release.py", "--tag", tag, "--makensis", str(makensis)], check=True)
    release, _ = read_package(folder, tag, commit)
    print(f"{tag} · {commit} · SHA-256 {release.sha256}")
    write_outputs(commit=commit)


def stage_channel(folder, channel, release, manifest, key, notes):
    index = channel / INDEX_NAME
    if index.is_file():
        previous = verify_signed_index(index.read_bytes(), key.public_key())
        if version_key(release.version) < version_key(previous.version):
            raise UpdateError(f"El canal ya ofrece una versión superior ({previous.version}).")
        if release.version == previous.version:
            if not release.matches(channel / manifest["tag"] / previous.filename):
                raise UpdateError("El canal ya ofrece un paquete distinto con ese número de versión.")
            return
    elif channel.exists():
        raise UpdateError("La carpeta del canal existe y falta su índice firmado.")
    alias = f"MostradorLocal-{release.version}-windows-x64.exe"
    destination = channel / manifest["tag"] / alias
    with TemporaryDirectory() as directory:
        signing = Path(directory)
        if destination.exists() and not release.matches(destination):
            raise UpdateError("Ya existe un instalador distinto para esa ruta del canal.")
        shutil.copyfile(folder / release.filename, signing / alias)
        manifest["installer"]["filename"] = alias
        manifest_path = signing / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        signed_index = sign_release(manifest_path, key, notes)
        verified = verify_signed_index(signed_index.read_bytes(), key.public_key())
        if not verified.matches(signing / alias):
            raise UpdateError("El paquete firmado no pudo verificarse.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(signing / alias, destination)
        shutil.copyfile(signed_index, index)


def publish_github(folder, tag, commit, notes):
    record = release_record(tag)
    if record and record["prerelease"]:
        raise UpdateError("No se puede promover un prerelease desde este flujo.")
    files = (folder / canonical_filename(tag), folder / "manifest.json")
    if record and not record["draft"]:
        with TemporaryDirectory() as directory:
            public = Path(directory)
            download_release(tag, public)
            for file in files:
                if digest(public / file.name) != digest(file):
                    raise UpdateError("El lanzamiento estable ya publicado contiene otros archivos.")
        return
    remote_tag = command("git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    if not remote_tag:
        repo = os.environ["GH_REPO"]
        command("gh", "api", "-X", "POST", f"repos/{repo}/git/refs", "-f", f"ref=refs/tags/{tag}", "-f", f"sha={commit}")
        remote_tag = command("git", "ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    if not remote_tag or remote_tag.splitlines()[-1].split()[0] != commit:
        raise UpdateError("La etiqueta remota cambió. Volvé a ejecutar el flujo.")
    if record:
        command("gh", "release", "upload", tag, *map(str, files), "--clobber")
        command("gh", "release", "edit", tag, "--draft=false", f"--notes={notes}")
    else:
        command("gh", "release", "create", tag, *map(str, files), "--verify-tag", "--title", f"Mostral {tag[1:]}",
                f"--notes={notes}")


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def publish(tag, commit, channel):
    if commit != trusted_commit(tag):
        raise UpdateError("El commit de compilación no coincide con la etiqueta seleccionada.")
    encoded_key = os.environ.pop("MOSTRAL_SIGNING_KEY", "")
    if not encoded_key:
        raise UpdateError("Falta MOSTRAL_SIGNING_KEY en el entorno mostral-produccion.")
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(encoded_key, validate=True))
    if key.public_key().public_bytes_raw().hex() != PRODUCTION_PUBLIC_KEY:
        raise UpdateError("La clave de GitHub no coincide con la clave pública incluida en Mostral.")
    folder = Path("dist/releases") / tag
    notes = os.environ.get("RELEASE_NOTES", "").strip()
    release, manifest = read_package(folder, tag, commit)
    stage_channel(folder, channel / PRODUCTION_CHANNEL_PATH, release, manifest, key, notes)
    publish_github(folder, tag, commit, notes)
    if command("git", "status", "--porcelain", cwd=channel):
        command("git", "add", "--", PRODUCTION_CHANNEL_PATH, cwd=channel)
        command("git", "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "commit", "-m", f"Publica Mostral {tag} en el canal firmado", cwd=channel)
        command("git", "push", "origin", "HEAD:refs/heads/canal-actualizaciones", cwd=channel)


def inspect_channel(channel, republish=False):
    production = channel / PRODUCTION_CHANNEL_PATH
    active = channel if republish and not production.is_dir() else production
    prefix = f"{PRODUCTION_CHANNEL_PATH}/" if active == production else ""
    index = active / INDEX_NAME
    current = index.read_bytes()
    if republish:
        with urlopen(f"{PAGES_URL}{prefix}{INDEX_NAME}", timeout=15) as response:
            if response.read(INDEX_LIMIT + 1) != current:
                raise UpdateError("El índice de la rama difiere del canal activo. Usá publicar con su etiqueta.")
    if active == production:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PRODUCTION_PUBLIC_KEY))
        release = verify_signed_index(current, key)
    else:
        release = Release.from_manifest(base64.b64decode(json.loads(current)["manifest"], validate=True))
    path = f"v{release.version}/{release.filename}"
    if not release.matches(active / path):
        raise UpdateError("El instalador del canal no coincide con el índice.")
    write_outputs(index_path=f"{prefix}{INDEX_NAME}", index_sha=digest(index),
                  asset=f"{prefix}{path}", asset_sha=release.sha256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    preparation = commands.add_parser("prepare")
    preparation.add_argument("tag")
    preparation.add_argument("makensis", type=Path)
    promotion = commands.add_parser("publish")
    promotion.add_argument("tag")
    promotion.add_argument("commit")
    promotion.add_argument("channel", type=Path)
    inspection = commands.add_parser("inspect-channel")
    inspection.add_argument("channel", type=Path)
    inspection.add_argument("--republish", action="store_true")
    args = parser.parse_args()
    try:
        if args.operation == "prepare":
            prepare(args.tag, args.makensis)
        elif args.operation == "publish":
            publish(args.tag, args.commit, args.channel)
        else:
            inspect_channel(args.channel, args.republish)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"No se pudo completar la publicación. {exc}\n")


if __name__ == "__main__":
    main()
