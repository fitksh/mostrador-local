"""Consulta de peso neto P_PESO de Kretz Aura y control de capturas."""

import json
import re
from dataclasses import dataclass
from itertools import cycle
from pathlib import Path
from time import monotonic, sleep

import serial


READ_TIMEOUT = 0.18
POLL_INTERVAL = 0.20
FRESH_FOR = 0.75
STABLE_SAMPLES = 3
REOPEN_AFTER = 5
FRAME = re.compile(rb"\x02(-?[0-9]{1,3})\.([0-9]{3})\r")


class ScaleError(ValueError):
    """La balanza no entregó un peso válido o no está configurada."""


@dataclass(frozen=True)
class ScaleConfig:
    port: str | None = None
    simulation: bool = False

    @classmethod
    def load(cls, path: Path):
        try:
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as exc:
            raise ScaleError("Revisá la configuración de balanza.json.") from exc
        if settings == {"modo": "simulador"}:
            return cls(simulation=True)
        if isinstance(settings, dict) and set(settings) == {"puerto"}:
            port = settings["puerto"]
            if isinstance(port, str) and re.fullmatch(r"COM[1-9][0-9]*", port.strip().upper()):
                return cls(port=port.strip().upper())
        raise ScaleError("Indicá el puerto COM o el modo simulador en balanza.json.")


def detected_ports() -> str:
    """Describe los puertos COM que Windows ve ahora, para elegir el de la Aura."""
    try:
        from serial.tools import list_ports
        ports = sorted(list_ports.comports(), key=lambda port: port.device)
    except Exception:  # noqa: BLE001 - el diagnóstico nunca debe frenar la lectura
        return ""
    if not ports:
        return " Windows no detecta puertos COM: revisá el cable USB."
    names = ", ".join(
        f"{port.device} ({port.description})" if port.description and port.description != "n/a"
        else port.device for port in ports
    )
    return f" Puertos detectados: {names}."


def open_serial(port: str):
    connection = serial.Serial(
        baudrate=9600, bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_TWO, timeout=READ_TIMEOUT, write_timeout=READ_TIMEOUT,
        xonxoff=False, rtscts=False, dsrdtr=False,
    )
    connection.dtr = False
    connection.rts = False
    connection.port = port
    connection.open()
    return connection


def read_net_grams(connection) -> int:
    connection.reset_input_buffer()
    if connection.write(b"P") != 1:
        raise ScaleError("Consulta de peso incompleta.")
    frame = connection.read_until(b"\r", size=10)
    if not frame:
        raise ScaleError("Tiempo de espera agotado.")
    match = FRAME.fullmatch(frame)
    if match is None:
        raise ScaleError("Trama de peso incompleta o inválida.")
    kilos, fraction = match.groups()
    grams = abs(int(kilos)) * 1000 + int(fraction)
    return -grams if kilos.startswith(b"-") else grams


@dataclass(frozen=True)
class Sample:
    at: float
    grams: int | None = None
    message: str = ""


class AuraReader:
    """Lee la Aura y reabre el puerto cuando deja de contestar.

    Un adaptador USB-serie puede quedar abierto pero mudo (por ejemplo, tras una
    suspensión de USB). Tras REOPEN_AFTER lecturas fallidas seguidas se cierra el
    puerto para que la próxima consulta lo vuelva a abrir, sin desenchufar el cable.
    """

    def __init__(self, connect, describe_ports=lambda: ""):
        self.connect = connect
        self.describe_ports = describe_ports
        self.connection = None
        self.failures = 0

    def sample(self) -> Sample:
        try:
            if self.connection is None:
                try:
                    self.connection = self.connect()
                except OSError:
                    return Sample(monotonic(), message="Puerto de la balanza no disponible." + self.describe_ports())
            grams = read_net_grams(self.connection)
        except serial.SerialTimeoutException:
            self.close()
            return Sample(monotonic(), message="Tiempo de espera agotado.")
        except OSError:
            self.close()
            return Sample(monotonic(), message="Balanza desconectada o puerto no disponible.")
        except ScaleError as exc:
            self.failures += 1
            if self.failures >= REOPEN_AFTER:
                self.close()
                return Sample(monotonic(), message=f"{exc} Reabriendo el puerto.")
            return Sample(monotonic(), message=str(exc))
        self.failures = 0
        return Sample(monotonic(), grams)

    def close(self):
        connection, self.connection = self.connection, None
        self.failures = 0
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass


class SimulatedAura:
    SCENARIOS = {
        "Plato vacío": (b"\x0200.000\r",),
        "300 g": (b"\x0200.300\r",),
        "2 kg": (b"\x0202.000\r",),
        "Movimiento": (b"\x0200.300\r", b"\x0200.319\r", b"\x0200.294\r"),
        "Trama incompleta": (b"\x0200.3",),
        "Sin respuesta": (b"",),
        "Desconectada": (None,),
    }

    def __init__(self):
        self.select("Plato vacío")

    def select(self, scenario: str):
        self.frames = cycle(self.SCENARIOS[scenario])

    def reset_input_buffer(self):
        pass

    def write(self, command: bytes) -> int:
        if command != b"P":
            raise ValueError("La Aura simulada sólo recibe P.")
        return len(command)

    def read_until(self, expected: bytes, size: int) -> bytes:
        frame = next(self.frames)
        if frame is None:
            raise OSError("Balanza simulada desconectada.")
        if not frame:
            sleep(READ_TIMEOUT)
        return frame[:size]

    def close(self):
        pass


class ScaleCapture:
    def __init__(self):
        self.sample = None
        self.repeats = 0
        self.locked = False

    def clear(self):
        self.sample = None
        self.repeats = 0

    def observe(self, sample: Sample):
        previous = self.sample
        if (sample.grams is not None and previous is not None and
                previous.grams == sample.grams and sample.at - previous.at <= FRESH_FOR):
            self.repeats = min(self.repeats + 1, STABLE_SAMPLES)
        else:
            self.repeats = 1
        self.sample = sample
        if sample.grams == 0 and self.repeats == STABLE_SAMPLES:
            self.locked = False

    def current(self, now: float) -> Sample | None:
        if self.sample is not None and now - self.sample.at <= FRESH_FOR:
            return self.sample
        return None

    def available(self, now: float) -> int | None:
        sample = self.current(now)
        if (sample is not None and sample.grams is not None and sample.grams > 0 and
                self.repeats == STABLE_SAMPLES and not self.locked):
            return sample.grams
        return None

    def status(self, now: float) -> str:
        sample = self.current(now)
        if sample is None:
            return "Esperando lectura fresca."
        if sample.grams is None:
            return sample.message
        if self.repeats < STABLE_SAMPLES:
            return "Peso en movimiento."
        if sample.grams <= 0:
            return "Plato en cero." if sample.grams == 0 else "Peso neto negativo."
        if self.locked:
            return "Peso capturado. Retirá el producto hasta que la balanza vuelva a cero."
        return "Peso estable."
