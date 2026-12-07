"""HTTPS transport and sessions for the private ARCA DyS POS API."""

import http.client
import json
import re
import socket
import ssl
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from threading import Event, Timer
from urllib.parse import urlsplit
from uuid import UUID

from mostrador.branding import APP_NAME
from mostrador.credentials import CredentialError, read_generic, write_generic

ARCA_STATION_TARGET = f"Dulce y Salado/{APP_NAME}/arca-dys/puesto"
ARCA_CA_FILENAME = "arca-dys-ca.crt"
POS_PREFIX = "/api/mostral/pos/v1/"
SESSION_PATH = POS_PREFIX + "session"
TIMEOUT = 5
MAX_RESPONSE = 32 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class ArcaProblem(Enum):
    TIMEOUT = "Se agotó el tiempo de espera."
    CONNECTION = "Sin conexión con el servidor."
    CERTIFICATE = "La verificación del certificado TLS falló."
    AUTH = "ARCA rechazó la credencial del puesto o del operador."
    FORBIDDEN = "ARCA denegó el acceso."
    ROUTE = "La ruta privada no está disponible."
    SERVICE = "El servicio devolvió un error."
    RESPONSE = "El servidor devolvió una respuesta inesperada."
    CUSTOMER_NOT_FOUND = "La cuenta ya no está disponible en Fiados."
    CUSTOMER_CONFLICT = "Hay una posible coincidencia. Revisá las cuentas en Fiados web antes de darla de alta."
    INVALID_REQUEST = "ARCA rechazó los datos. Revisá los campos o iniciá una nueva búsqueda."


class ArcaError(ValueError):
    def __init__(self, problem: ArcaProblem):
        super().__init__(problem.value)
        self.problem = problem


@dataclass(frozen=True)
class Station:
    label: str
    origin: str
    token: str = field(repr=False)

    @classmethod
    def parse(cls, label: str, origin: str, token: str):
        label, origin, token = label.strip(), origin.strip(), token.strip()
        if not label or len(label) > 60 or not label.isprintable():
            raise CredentialError("Ingresá un nombre de puesto de hasta 60 caracteres.")
        if not TOKEN.fullmatch(token):
            raise CredentialError("Ingresá el token de puesto emitido por ARCA DyS.")
        try:
            url = urlsplit(origin)
            port = url.port
        except ValueError:
            raise CredentialError("Ingresá un origen HTTPS válido para ARCA DyS.") from None
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or "?" in origin or "#" in origin or "\\" in origin
                or not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", url.netloc)
                or not origin.isascii() or not origin.isprintable() or port == 0):
            raise CredentialError("Ingresá un origen HTTPS válido para ARCA DyS.")
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        authority = f"{host}:{port}" if port not in (None, 443) else host
        return cls(label, f"https://{authority}", token)


class StationStore:
    def __init__(self, target: str = ARCA_STATION_TARGET):
        self.target = target

    def read(self) -> Station | None:
        secret = read_generic(self.target)
        if secret is None:
            return None
        try:
            record = json.loads(secret)
            if not isinstance(record, list) or len(record) != 3 or not all(isinstance(x, str) for x in record):
                raise ValueError
            return Station.parse(*record)
        except ValueError:
            raise CredentialError("La configuración guardada del puesto ARCA tiene un formato inválido.") from None

    def write(self, station: Station) -> None:
        # Keep the destination and its token together in Windows Credential Manager.
        write_generic(self.target, station.label, json.dumps([station.label, station.origin, station.token]))


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError
    return timestamp


@dataclass(frozen=True)
class CashShift:
    shift_id: UUID
    opened_at: datetime
    business_date: date


@dataclass(frozen=True)
class SessionInfo:
    station_id: UUID
    operator_id: UUID
    permissions: frozenset[str]
    expires_at: datetime
    cash_register_id: UUID | None
    active_cash_shift: CashShift | None

    @classmethod
    def parse(cls, record: dict):
        try:
            permissions = record["permissions"]
            if not isinstance(permissions, list) or not all(isinstance(value, str) for value in permissions):
                raise ValueError
            register = record["cash_register_id"]
            shift = record["active_cash_shift"]
            active_shift = None
            if shift is not None:
                if register is None:
                    raise ValueError
                active_shift = CashShift(
                    UUID(shift["shift_id"]), _timestamp(shift["opened_at"]), date.fromisoformat(shift["business_date"]),
                )
            return cls(
                UUID(record["station_id"]), UUID(record["operator_id"]), frozenset(permissions),
                _timestamp(record["expires_at"]), UUID(register) if register is not None else None, active_shift,
            )
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ArcaError(ArcaProblem.RESPONSE) from None


@dataclass(frozen=True)
class LoginSession:
    operator: str
    info: SessionInfo
    token: str = field(repr=False)


class ArcaClient:
    def __init__(self, station: Station, ca_path: Path):
        self.station = station
        self.ca_path = ca_path

    def check(self) -> None:
        health = self.request("GET", "/health", 200)
        if health.get("status") != "ok":
            raise ArcaError(ArcaProblem.RESPONSE)

    def login(self, operator: str, password: str) -> LoginSession:
        record = self.request("POST", SESSION_PATH, 201, body={"username": operator, "password": password})
        token = record.get("operator_token")
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise ArcaError(ArcaProblem.RESPONSE)
        return LoginSession(operator, SessionInfo.parse(record), token)

    def refresh(self, session: LoginSession) -> LoginSession:
        info = SessionInfo.parse(self.request("GET", SESSION_PATH, 200, operator_token=session.token))
        if (info.station_id, info.operator_id) != (session.info.station_id, session.info.operator_id):
            raise ArcaError(ArcaProblem.RESPONSE)
        return LoginSession(session.operator, info, session.token)

    def logout(self, session: LoginSession) -> None:
        self.request("DELETE", SESSION_PATH, 204, operator_token=session.token)

    def request(self, method, path, expected, *, body=None, operator_token=None, errors=None):
        url = urlsplit(self.station.origin)
        headers = {"Accept": "application/json"}
        if path.startswith(POS_PREFIX):
            headers["X-Mostral-Station-Token"] = self.station.token
        if operator_token is not None:
            headers["Authorization"] = f"Bearer {operator_token}"
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body).encode("utf-8")

        try:
            context = ssl.create_default_context(cafile=str(self.ca_path) if self.ca_path.exists() else None)
        except (OSError, ValueError):
            raise ArcaError(ArcaProblem.CERTIFICATE) from None

        expired = Event()
        try:
            # Direct HTTPS to the configured origin, without proxy or redirect handling.
            with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=TIMEOUT, context=context)) as conn:
                conn.connect()
                deadline = Timer(TIMEOUT, _interrupt, args=(conn.sock, expired))
                deadline.daemon = True
                deadline.start()
                try:
                    conn.request(method, path, body=payload, headers=headers)
                    with conn.getresponse() as response:
                        result = self._read_response(response, expected, errors)
                finally:
                    deadline.cancel()
                if expired.is_set():
                    raise ArcaError(ArcaProblem.TIMEOUT)
                return result
        except TimeoutError:
            raise ArcaError(ArcaProblem.TIMEOUT) from None
        except ssl.SSLError:
            raise ArcaError(ArcaProblem.CERTIFICATE) from None
        except (OSError, http.client.HTTPException):
            problem = ArcaProblem.TIMEOUT if expired.is_set() else ArcaProblem.CONNECTION
            raise ArcaError(problem) from None
        except ArcaError:
            if expired.is_set():
                raise ArcaError(ArcaProblem.TIMEOUT) from None
            raise

    @staticmethod
    def _read_response(response, expected, errors=None):
        statuses = (expected,) if isinstance(expected, int) else expected
        if response.status not in statuses:
            if errors and response.status in errors:
                code, problem = errors[response.status]
                if ArcaClient._read_json(response).get("code") == code:
                    raise ArcaError(problem)
            problem = {
                401: ArcaProblem.AUTH, 403: ArcaProblem.FORBIDDEN, 404: ArcaProblem.ROUTE,
            }.get(response.status, ArcaProblem.SERVICE if response.status >= 500 else ArcaProblem.RESPONSE)
            raise ArcaError(problem)
        if response.status == 204:
            return None
        return ArcaClient._read_json(response)

    @staticmethod
    def _read_json(response):
        if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ArcaError(ArcaProblem.RESPONSE)
        try:
            data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise ValueError
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, RecursionError):
            raise ArcaError(ArcaProblem.RESPONSE) from None


def _interrupt(sock, expired: Event) -> None:
    expired.set()
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
