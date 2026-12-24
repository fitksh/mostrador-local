"""Client for the central Fiados accounts shared with ARCA's web interface."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode
from uuid import uuid4

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem
from mostrador.credentials import CredentialError

CUSTOMERS = POS_PREFIX + "credit-customers"
READ_CREDIT = "read_credit"
CREATE_CUSTOMER = "create_credit_customer"
MOVEMENT_LABELS = {
    "opening": "Saldo anterior incorporado", "purchase": "Compra fiada",
    "payment": "Pago", "reversal": "Anulación",
}
ACCOUNT_ERRORS = {
    404: ("not_found", ArcaProblem.CUSTOMER_NOT_FOUND),
    422: ("invalid_request", ArcaProblem.INVALID_REQUEST),
}
CREATE_ERRORS = {
    409: ("customer_conflict", ArcaProblem.CUSTOMER_CONFLICT),
    422: ("invalid_request", ArcaProblem.INVALID_REQUEST),
}


@dataclass(frozen=True)
class Account:
    customer_id: int | str
    name: str
    alias: str
    phone: str | None
    balance: int
    creation_id: str | None = None

    @classmethod
    def parse(cls, value):
        name, alias, phone, balance = (value[key] for key in ("name", "alias", "phone", "balance"))
        if (not isinstance(name, str) or not name.strip() or not isinstance(alias, str)
                or (phone is not None and not re.fullmatch(r"[1-9][0-9]{9}", phone))
                or not re.fullmatch(r"(0|[1-9][0-9]*)\.00", balance)):
            raise ValueError
        return cls(_identifier(value["customer_id"]), name, alias, phone, int(balance[:-3]), value.get("creation_id"))


def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.casefold()) if not unicodedata.combining(c))


def filter_accounts(accounts, query):
    terms = _fold(query).split()
    def matches(person):
        text = _fold(f"{person.name} {person.alias} {person.phone or ''}")
        return all(term in text for term in terms)
    return sorted(filter(matches, accounts), key=lambda p: (_fold(p.name), _fold(p.alias), str(p.customer_id)))


@dataclass(frozen=True)
class Movement:
    movement_id: int
    label: str
    day: date
    delta: Decimal

    @classmethod
    def parse(cls, value):
        delta = value["delta"]
        if not re.fullmatch(r"-?[0-9]+\.[0-9]{2}", delta):
            raise ValueError
        return cls(_identifier(value["movement_id"]), MOVEMENT_LABELS[value["kind"]],
                   date.fromisoformat(value["business_date"]), Decimal(delta))


def customer_fields(name, alias, phone):
    name, alias, phone = name.strip(), alias.strip(), phone.strip()
    if not 1 <= len(name) <= 150 or not name.isprintable() or len(alias) > 80 or (alias and not alias.isprintable()):
        raise CredentialError("Ingresá un nombre de hasta 150 caracteres y un alias de hasta 80.")
    if phone and not re.fullmatch(r"[1-9][0-9]{9}", phone):
        raise CredentialError("Usá 10 dígitos con código de área, sin 0 inicial ni 15.")
    return {"name": name, "alias": alias, "phone": phone or None}


def customer_command(session, fields):
    return dict(fields, operation_id=str(uuid4()), occurred_at=datetime.now(timezone.utc).isoformat(),
                station_id=str(session.info.station_id), operator_id=str(session.info.operator_id))


class FiadosClient:
    def __init__(self, transport, session):
        self.transport = transport
        self.token = session.token

    def search(self, query, cursor=None):
        return self._page(CUSTOMERS, Account, cursor, q=query)

    def all_accounts(self):
        people = []
        cursor = None
        while True:
            page, cursor = self.search("", cursor)
            for person in page:
                if people and person.customer_id <= people[-1].customer_id:
                    raise ArcaError(ArcaProblem.RESPONSE)
                people.append(person)
            if cursor is None:
                return people

    def account(self, customer_id):
        record = self.transport.request("GET", f"{CUSTOMERS}/{customer_id}", 200,
                                        operator_token=self.token, errors=ACCOUNT_ERRORS)
        try:
            account = Account.parse(record)
            if account.customer_id != customer_id:
                raise ValueError
            return account
        except (KeyError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None

    def movements(self, customer_id, cursor=None):
        return self._page(f"{CUSTOMERS}/{customer_id}/movements", Movement, cursor)

    def create_customer(self, command):
        receipt = self.transport.request("POST", CUSTOMERS, (200, 201), body=command,
                                         operator_token=self.token, errors=None if command.get("offline") else CREATE_ERRORS,
                                         error_details=bool(command.get("offline")))
        try:
            if receipt["operation_id"] != command["operation_id"] or receipt["operation_type"] != "create_customer":
                raise ValueError
            self.creation_received_at = receipt.get("received_at")
            return _identifier(receipt["resource_id"])
        except (KeyError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None

    def _page(self, path, model, cursor, **params):
        if cursor is not None:
            params["cursor"] = cursor
        if params:
            path += "?" + urlencode(params)
        record = self.transport.request("GET", path, 200, operator_token=self.token, errors=ACCOUNT_ERRORS)
        try:
            items, next_cursor = record["items"], record["next_cursor"]
            if (not isinstance(items, list) or len(items) > 25
                    or (next_cursor is not None and (not isinstance(next_cursor, str)
                        or not 1 <= len(next_cursor) <= 160 or next_cursor == cursor or not items))):
                raise ValueError
            return [model.parse(item) for item in items], next_cursor
        except (KeyError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None


def _identifier(value):
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise ValueError
    return value
