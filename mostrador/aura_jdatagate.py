"""Acceso al catálogo de la Aura mediante el JDataGate de iTegra."""

import os
import re
import subprocess
from pathlib import Path
from tempfile import mkdtemp

from mostrador.aura_catalog import AuraError, AuraProduct
from mostrador.windows_process import start_external_process


DEFAULT_ITEGRA = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "iTegra"
LOGGING = """log4j.rootLogger=INFO,A1
log4j.appender.A1=org.apache.log4j.ConsoleAppender
log4j.appender.A1.layout=org.apache.log4j.PatternLayout
log4j.appender.A1.layout.ConversionPattern=%d %-5p %C{1} - %m%n
"""


def read_inventory(data: str, log: str, device: int) -> dict[int, AuraProduct]:
    prefix = f"H{device:02d}05"
    responses = re.findall(r"Respuesta:[ \t]*(H[^\r\n]+)", log)
    if not responses or not re.fullmatch(re.escape(prefix) + r"40(?:[!-~]{2})?", responses[-1]):
        raise AuraError("La Aura no confirmó el fin de lectura. Revisá DATOS, el cable y el puerto.")
    fields = re.compile(re.escape(prefix) + r"01([0-9]{6})([ -~]{16})([NPAB])([ -~]{6})([0-9]{6})([0-9]{4})([0-9]{3})")
    rows = data.rstrip("\r\n").splitlines()
    if [response[:49] for response in responses if response.startswith(prefix + "01")] != rows:
        raise AuraError("El volcado de la Aura quedó incompleto o difiere de las respuestas recibidas.")
    inventory = {}
    last = 0
    for line in rows:
        match = fields.fullmatch(line)
        if match is None:
            raise AuraError("La Aura devolvió una ficha con formato no reconocido.")
        number, name, kind, code, amount, tare, expiry = match.groups()
        plu = int(number)
        if not last < plu <= 9999:
            raise AuraError("La lectura tiene un PLU duplicado, fuera de orden o de rango.")
        inventory[plu] = AuraProduct(plu, name.rstrip(), kind, code, int(amount), tare, expiry)
        last = plu
    return inventory


class JDataGate:
    def __init__(self, root: Path, port: str, device: int, data_directory: Path):
        match = re.fullmatch(r"COM([1-9][0-9]{0,2})", port.upper())
        if match is None or not 1 <= device <= 99:
            raise AuraError("Indicá un puerto COM y el número de equipo de la Aura.")
        self.port = int(match.group(1))
        self.device = device
        self.directory = data_directory / f"COM{self.port}-equipo-{device:02d}"
        root = root.resolve()
        folder = root / "kSolutions" / "DataGate"
        java = root / "jreK" / "bin" / "java.exe"
        jar = folder / "DataGate.jar"
        if not java.is_file() or not jar.is_file():
            raise AuraError(f"No encontré el Java y JDataGate 2.30 de iTegra en {root}.")
        native = ";".join(str(item) for item in (java.parent, root / "jreK" / "lib", folder))
        self.args = [str(java), f"-Djava.library.path={native}", "-Dlog4j.configuration=file:log4j.properties",
                     "-cp", str(jar), "DataGate.JDataGate", "/nografico"]

    def read(self) -> dict[int, AuraProduct]:
        out = self._run([f"H{self.device:02d}5005000000"], "lectura")
        export = out / "EXT.JDG"
        try:
            return read_inventory(export.read_text(encoding="cp1252") if export.exists() else "",
                                  (out / "JDataGate.log").read_text(encoding="cp1252"), self.device)
        except (AuraError, OSError) as exc:
            raise AuraError(f"{exc}\nRegistro: {out}") from exc

    def write(self, changes) -> None:
        if changes:
            self._run([change.command(self.device) for change in changes], "carga")

    def _run(self, commands: list[str], purpose: str) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        out = Path(mkdtemp(prefix=f"{purpose}-", dir=self.directory))
        (out / "CONF.JDG").write_bytes(b"00\r\n")
        (out / "COM.JDG").write_bytes(f'"{self.device:02d}","H","1","COM","{self.port}","9600"\r\n'.encode("ascii"))
        (out / "INFO.JDG").write_bytes(("\r\n".join(commands) + "\r\n").encode("ascii"))
        (out / "log4j.properties").write_text(LOGGING, encoding="ascii")
        try:
            with (out / "JDataGate.log").open("wb") as log, start_external_process(
                self.args, cwd=out, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                try:
                    code = process.wait(timeout=15 * 60)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise AuraError("JDataGate superó el tiempo máximo de comunicación.") from None
            if code != 0:
                raise AuraError(f"JDataGate terminó con código {code}.")
        except (AuraError, OSError) as exc:
            raise AuraError(f"{exc}\nRegistro: {out}") from exc
        return out
