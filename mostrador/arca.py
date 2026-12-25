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
QR_PATH = POS_PREFIX + "payments/qr"
TIMEOUT = 5
MAX_RESPONSE = 32 * 1024
MAX_PDF_RESPONSE = 8 * 1024 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class ArcaProblem(Enum):
    TIMEOUT = "Se agotó el tiempo de espera."
    CONNECTION = "Sin conexión con el servidor."
    CERTIFICATE = "Falló el certificado TLS. Revisá fecha y hora de Windows y pedí al administrador que verifique el certificado de ArcaDyS."
    AUTH = "ARCA rechazó la credencial del puesto o del operador."
    FORBIDDEN = "ARCA denegó el acceso."
    ROUTE = "La ruta privada no está disponible."
    SESSION_DOWN = "ArcaDyS no pudo verificar la sesión. Reintentaremos automáticamente."
    SERVICE = "El servicio devolvió un error."
    RESPONSE = "El servidor devolvió una respuesta inesperada."
    CUSTOMER_NOT_FOUND = "La cuenta ya no está disponible en Fiados."
    CUSTOMER_CONFLICT = "Hay una posible coincidencia. Revisá las cuentas en Fiados web antes de darla de alta."
    INVALID_REQUEST = "ARCA rechazó los datos. Revisá los campos o iniciá una nueva búsqueda."


class ArcaError(ValueError):
    def __init__(self, problem: ArcaProblem, *, status=None, code=None, detail=None, unsent=False):
        super().__init__(problem.value)
        self.problem = problem
        self.status = status
        self.code = code
        self.detail = detail
        self.unsent = unsent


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
class OfflineCash:
    authorization_id: UUID
    valid_from: datetime
    valid_until: datetime
    supports_sale_origin: bool = False

    def valid_at(self, now):
        return self.valid_from <= now < self.valid_until


@dataclass(frozen=True)
class SessionInfo:
    station_id: UUID
    operator_id: UUID
    permissions: frozenset[str]
    expires_at: datetime
    cash_register_id: UUID | None
    active_cash_shift: CashShift | None
    offline_cash: OfflineCash | None = None
    station_expires_at: datetime | None = None
    server_time: datetime | None = None
    last_sale_seq: int | None = None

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
            expires_at = _timestamp(record["expires_at"])
            grant = record.get("offline_cash")
            offline_cash = None
            if grant is not None:
                supported = grant.get("supports_sale_origin", False)
                if type(supported) is not bool:
                    raise ValueError
                offline_cash = OfflineCash(UUID(grant["authorization_id"]), _timestamp(grant["valid_from"]),
                                           _timestamp(grant["valid_until"]), supported)
                if not offline_cash.valid_from < offline_cash.valid_until <= expires_at:
                    raise ValueError
            sequence = record.get("last_sale_seq")
            if sequence is not None and (type(sequence) is not int or not 0 <= sequence < 2**31):
                raise ValueError
            return cls(
                UUID(record["station_id"]), UUID(record["operator_id"]), frozenset(permissions),
                expires_at, UUID(register) if register is not None else None, active_shift, offline_cash,
                _timestamp(record["station_expires_at"]) if record.get("station_expires_at") else None,
                _timestamp(record["server_time"]) if record.get("server_time") else None, sequence,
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
        try:
            info = SessionInfo.parse(self.request("GET", SESSION_PATH, 200, operator_token=session.token))
        except ArcaError as error:
            if error.problem is ArcaProblem.SERVICE and error.status in (500, 502, 503, 504):
                raise ArcaError(ArcaProblem.SESSION_DOWN, status=error.status) from None
            raise
        if (info.station_id, info.operator_id) != (session.info.station_id, session.info.operator_id):
            raise ArcaError(ArcaProblem.RESPONSE)
        return LoginSession(session.operator, info, session.token)

    def logout(self, session: LoginSession) -> None:
        self.request("DELETE", SESSION_PATH, 204, operator_token=session.token)

    def qr_status(self, session):
        try:
            status = self.request("GET", QR_PATH + "/status", 200, operator_token=session.token,
                                  error_details=True)
        except ArcaError as error:
            if error.status == 404:
                return {"enabled": False, "reason": None}
            raise
        if not isinstance(status.get("enabled"), bool):
            raise ArcaError(ArcaProblem.RESPONSE)
        return status

    def create_qr(self, session, request_id, shift_id, amount):
        body = dict(request_id=request_id, shift_id=shift_id, amount=f"{amount:.2f}")
        return self.request("POST", QR_PATH, (200, 201), operator_token=session.token,
                            body=body, error_details=True)

    def get_qr(self, session, request_id):
        return self.request("GET", f"{QR_PATH}/{request_id}", 200, operator_token=session.token,
                            error_details=True)

    def cancel_qr(self, session, request_id):
        return self.request("POST", f"{QR_PATH}/{request_id}/cancel", 200, operator_token=session.token,
                            error_details=True)

    def download_pdf(self, path, session):
        return self.request("GET", path, 200, operator_token=session.token, error_details=True,
                            max_response=MAX_PDF_RESPONSE, pdf=True)

    def request(self, method, path, expected, *, body=None, operator_token=None, errors=None,
                error_details=False, max_response=MAX_RESPONSE, pdf=False, allow_null=False, timeout=TIMEOUT):
        url = urlsplit(self.station.origin)
        headers = {"Accept": "application/pdf" if pdf else "application/json"}
        if path.startswith(POS_PREFIX):
            headers["X-Mostral-Station-Token"] = self.station.token
        if operator_token is not None:
            headers["Authorization"] = f"Bearer {operator_token}"
        payload = None
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/octet-stream"
            payload = body
        elif body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        try:
            context = ssl.create_default_context(cafile=str(self.ca_path) if self.ca_path.exists() else None)
        except (OSError, ValueError):
            raise ArcaError(ArcaProblem.CERTIFICATE, unsent=True) from None

        unsent = True
        expired = Event()
        try:
            # Direct HTTPS to the configured origin, without proxy or redirect handling.
            with closing(http.client.HTTPSConnection(url.hostname, url.port, timeout=timeout, context=context)) as conn:
                conn.connect()
                deadline = Timer(timeout, _interrupt, args=(conn.sock, expired))
                deadline.daemon = True
                deadline.start()
                try:
                    unsent = False
                    conn.request(method, path, body=payload, headers=headers)
                    with conn.getresponse() as response:
                        result = self._read_response(response, expected, errors, error_details, max_response, pdf,
                                                     allow_null=allow_null)
                finally:
                    deadline.cancel()
                if expired.is_set():
                    raise ArcaError(ArcaProblem.TIMEOUT)
                return result
        except TimeoutError:
            raise ArcaError(ArcaProblem.TIMEOUT, unsent=unsent) from None
        except ssl.SSLError:
            raise ArcaError(ArcaProblem.CERTIFICATE, unsent=unsent) from None
        except (OSError, http.client.HTTPException):
            problem = ArcaProblem.TIMEOUT if expired.is_set() else ArcaProblem.CONNECTION
            raise ArcaError(problem, unsent=unsent) from None
        except ArcaError:
            if expired.is_set():
                raise ArcaError(ArcaProblem.TIMEOUT) from None
            raise

    @staticmethod
    def _read_response(response, expected, errors=None, error_details=False, max_response=MAX_RESPONSE, pdf=False,
                       *, allow_null=False):
        statuses = (expected,) if isinstance(expected, int) else expected
        if response.status not in statuses:
            if errors and response.status in errors:
                code, problem = errors[response.status]
                if ArcaClient._read_json(response).get("code") == code:
                    raise ArcaError(problem)
            problem = {
                401: ArcaProblem.AUTH, 403: ArcaProblem.FORBIDDEN, 404: ArcaProblem.ROUTE,
            }.get(response.status, ArcaProblem.SERVICE if response.status >= 500 else ArcaProblem.RESPONSE)
            code = None
            detail = None
            if error_details:
                try:
                    record = ArcaClient._read_json(response)
                    value = record.get("code")
                    if isinstance(value, str) and re.fullmatch(r"[a-z_]{1,64}", value):
                        code = value
                    message = record.get("message")
                    if isinstance(message, str):
                        detail = " ".join(message[:500].split())
                except ArcaError:
                    pass
            raise ArcaError(problem, status=response.status, code=code, detail=detail)
        if response.status == 204:
            return None
        if pdf:
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            data = response.read(max_response + 1)
            if content_type != "application/pdf" or len(data) > max_response or not data.startswith(b"%PDF-"):
                raise ArcaError(ArcaProblem.RESPONSE)
            return data
        return ArcaClient._read_json(response, max_response, allow_null=allow_null)

    @staticmethod
    def _read_json(response, max_response=MAX_RESPONSE, *, allow_null=False):
        if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ArcaError(ArcaProblem.RESPONSE)
        try:
            data = response.read(max_response + 1)
            if len(data) > max_response:
                raise ValueError
            result = json.loads(data)
            if allow_null and result is None:
                return None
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
