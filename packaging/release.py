"""Build and test a Windows installer from an exact Git tag."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
from importlib.metadata import version as package_version
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parent.parent
STABLE_TAG = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def git(*args: str) -> str:
    return subprocess.check_output(["git", "-C", ROOT, *args], text=True).strip()


def build_release(tag: str, makensis: Path) -> Path:
    if not STABLE_TAG.fullmatch(tag):
        raise ValueError("La etiqueta debe tener el formato estable vMAJOR.MINOR.PATCH.")
    if sysconfig.get_platform() != "win-amd64":
        raise ValueError("Se requiere Python para Windows x64.")
    if not makensis.is_file():
        raise ValueError("Indicá la ruta al ejecutable makensis.exe.")

    commit = git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    if commit != git("rev-parse", "HEAD"):
        raise ValueError("El checkout debe estar en el commit de la etiqueta.")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Usá un checkout limpio para compilar el lanzamiento.")

    version = tag[1:]
    filename = f"Mostral-{version}-windows-x64.exe"
    output = ROOT / "dist" / "releases" / tag
    if output.exists():
        raise FileExistsError(f"Ya existe {output}.")
    toolchain = {
        "python": platform.python_version(),
        "pyinstaller": package_version("pyinstaller"),
        "nsis": subprocess.check_output([makensis, "/VERSION"], text=True).strip(),
    }
    powershell = shutil.which("pwsh.exe") or "powershell.exe"
    # Use tracked files from the tag, including for tests, even if the checkout has ignored files.
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    work_root = ROOT / "build"
    work_root.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="release-", dir=work_root) as work:
        archive = Path(work) / "source.zip"
        source = Path(work) / "src"
        git("archive", "--format=zip", f"--output={archive}", commit)
        with ZipFile(archive) as snapshot:
            snapshot.extractall(source)
        subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=source, env=env, check=True,
        )
        subprocess.run(
            [
                powershell, "-NoProfile", "-NonInteractive", "-File", source / "packaging" / "build.ps1",
                "-MakeNsis", makensis, "-Python", sys.executable, "-Version", version,
            ],
            cwd=source, env=env, check=True,
        )
        runtime = source / "dist" / "Mostral" / "_internal"
        if not (runtime / "_tcl_data" / "init.tcl").is_file() or not (runtime / "_tk_data" / "tk.tcl").is_file():
            raise ValueError("El ejecutable se generó sin Tcl/Tk. Revisá la instalación de Python.")
        bundled_version = runtime / "mostrador" / "app-version.txt"
        if not bundled_version.is_file() or bundled_version.read_text(encoding="ascii").strip() != version:
            raise ValueError("La versión incluida en el ejecutable no coincide con la etiqueta.")
        for asset in ("logo.png", "icono.ico"):
            if (runtime / "mostrador" / asset).read_bytes() != (source / "mostrador" / asset).read_bytes():
                raise ValueError(f"El recurso {asset} incluido no coincide con la etiqueta.")
        installer = source / "dist" / filename
        with installer.open("rb") as binary:
            sha256 = hashlib.file_digest(binary, "sha256").hexdigest()
        manifest = {
            "schema": 1,
            "version": version,
            "tag": tag,
            "commit": commit,
            "platform": "windows-x64",
            "install_mode": "mostrador-nsis-v1",
            "installer": {"filename": filename, "size": installer.stat().st_size, "sha256": sha256},
            "toolchain": toolchain,
        }

        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".build-", dir=output.parent) as staging:
            package = Path(staging) / "package"
            package.mkdir()
            shutil.copyfile(installer, package / filename)
            (package / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            package.rename(output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--makensis", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(build_release(args.tag, args.makensis.resolve()))
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Error al preparar el lanzamiento. {exc}\n")


if __name__ == "__main__":
    main()
