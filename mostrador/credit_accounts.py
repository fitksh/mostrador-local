"""Copia por servidor y puesto. Los movimientos se proyectan desde su cola original."""
import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from time import time

from mostrador.arca import ArcaError, ArcaProblem
from mostrador.recovery_log import archive
from mostrador.fiados import Account, customer_command


def migrate_accounts(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS credit_account (
            origin TEXT NOT NULL, station TEXT NOT NULL, customer_id NOT NULL,
            name TEXT NOT NULL, alias TEXT NOT NULL, phone TEXT, balance INTEGER NOT NULL,
            updated_at TEXT NOT NULL, creation TEXT,
            PRIMARY KEY (origin, station, customer_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS credit_snapshot (
            origin TEXT NOT NULL, station TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (origin, station)
        )
    """)
    if "review" not in {row[1] for row in db.execute("PRAGMA table_info(credit_operation)")}:
        db.execute("ALTER TABLE credit_operation ADD COLUMN review TEXT")
    db.execute("DROP INDEX IF EXISTS one_pending_collection")
    db.execute("""
        CREATE UNIQUE INDEX one_pending_collection ON credit_operation(kind)
        WHERE kind = 'credit_payment' AND received_at IS NULL AND json_extract(command, '$.offline') IS NOT 1
    """)


def migrate_credit_recovery(db):
    for table, definitions in (
        ("credit_account", ("creation_review TEXT", "creation_retry REAL NOT NULL DEFAULT 0")),
        ("credit_operation", ("lookup_only INTEGER NOT NULL DEFAULT 0",)),
    ):
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for definition in definitions:
            if definition.split()[0] not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
    db.execute("DROP INDEX IF EXISTS one_pending_collection")
    db.execute("""
        CREATE UNIQUE INDEX one_pending_collection ON credit_operation(
            origin, json_extract(command, '$.station_id'), json_extract(command, '$.customer_id'))
        WHERE kind = 'credit_payment' AND received_at IS NULL AND json_extract(command, '$.offline') IS NOT 1
    """)


def delta(command):
    if "amount" in command:
        return -int(Decimal(command["amount"]))
    return next(int(Decimal(p["amount"])) for p in command["payments"] if p["method"] == "on_account")


def apply_confirmation(db, origin, command):
    db.execute("""UPDATE credit_account SET balance = balance + ?
                  WHERE origin = ? AND station = ? AND customer_id = ?""",
               (delta(command), origin, command["station_id"], command["customer_id"]))


class CreditAccounts:
    def __init__(self, drafts, origin, session):
        self.drafts = drafts
        self.scope = origin, str(session.info.station_id)
        self.session = session

    def read(self):
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN")
            timestamp = db.execute("SELECT updated_at FROM credit_snapshot WHERE origin=? AND station=?",
                                   self.scope).fetchone()
            rows = db.execute("""SELECT customer_id, name, alias, phone, balance, creation_id FROM credit_account
                                 WHERE origin=? AND station=?""", self.scope)
            people = {row[0]: Account(*row) for row in rows}
            pending = db.execute("""SELECT command, review FROM credit_operation WHERE origin=?
                                 AND json_extract(command, '$.station_id')=? AND received_at IS NULL""", self.scope)
            reviews = db.execute("""SELECT customer_id, creation_review FROM credit_account
                                    WHERE origin=? AND station=? AND creation_review IS NOT NULL""",
                                 self.scope).fetchall()
            for raw, review in pending:
                command = json.loads(raw)
                person = people.get(command["customer_id"])
                if review:
                    reviews.append((command["operation_id"], review))
                    continue
                if person:
                    people[person.customer_id] = replace(person, balance=person.balance + delta(command))
        return people, datetime.fromisoformat(timestamp[0]) if timestamp else None, reviews

    def refresh(self, api):
        # No sumar dos veces una operación cuyo acuse pudo perderse. Retener
        # únicamente esas cuentas hasta conciliar y actualizar el resto.
        people = api.all_accounts()
        now = datetime.now(timezone.utc).isoformat()
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            uncertain = {row[0] for row in db.execute("""
                SELECT json_extract(command, '$.customer_id') FROM credit_operation
                WHERE origin=? AND json_extract(command, '$.station_id')=?
                  AND received_at IS NULL AND attempts > 0 AND (review IS NULL OR lookup_only)
            """, self.scope)}
            db.execute("""DELETE FROM credit_account WHERE origin=?1 AND station=?2 AND creation IS NULL
                          AND customer_id NOT IN (
                            SELECT json_extract(command, '$.customer_id') FROM credit_operation
                            WHERE origin=?1 AND json_extract(command, '$.station_id')=?2
                              AND received_at IS NULL AND attempts > 0 AND (review IS NULL OR lookup_only)
                          )""", self.scope)
            db.executemany("""INSERT INTO credit_account
                           (origin, station, customer_id, name, alias, phone, balance, updated_at, creation_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           [(*self.scope, p.customer_id, p.name, p.alias, p.phone, p.balance, now, p.creation_id)
                            for p in people if p.customer_id not in uncertain])
            oldest = db.execute("""SELECT MIN(updated_at) FROM credit_account
                                   WHERE origin=? AND station=? AND creation IS NULL""", self.scope).fetchone()[0]
            db.execute("INSERT OR REPLACE INTO credit_snapshot VALUES (?, ?, ?)", (*self.scope, oldest or now))
        return not uncertain

    def queue(self, *, details=False):
        with closing(self.drafts.connect()) as db:
            rows = db.execute("""
                SELECT operation_id, review, kind, json_extract(command, '$.customer_id'), retry_at
                FROM credit_operation WHERE origin=?
                  AND json_extract(command, '$.station_id')=? AND received_at IS NULL
                UNION ALL
                SELECT customer_id, creation_review, 'create', customer_id, creation_retry
                FROM credit_account WHERE origin=? AND station=? AND creation IS NOT NULL
                ORDER BY 3, 1
            """, (*self.scope, *self.scope)).fetchall()
        if not details:
            return [(row[0], row[1]) for row in rows]
        labels = {"create": "Alta", "credit_payment": "Abono", "sale": "Compra"}
        result = []
        for identifier, review, kind, customer, retry_at in rows:
            message = "Pendiente de confirmación en ARCA."
            if kind != "create" and isinstance(customer, str):
                message = "Espera el alta de esta cuenta."
            elif retry_at > time():
                message = "Sin confirmación. Esperando para volver a consultar."
            result.append((identifier, f"{labels[kind]} · Cuenta {customer} · {review or message}"))
        return result

    def create(self, fields):
        command = dict(customer_command(self.session, fields), offline=True)
        person = Account(command["operation_id"], **fields, balance=0, creation_id=command["operation_id"])
        with closing(self.drafts.connect()) as db, db:
            db.execute("""INSERT INTO credit_account
                           (origin, station, customer_id, name, alias, phone, balance, updated_at, creation, creation_id)
                           VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                       (*self.scope, person.customer_id, person.name, person.alias, person.phone,
                        command["occurred_at"], json.dumps(command), person.creation_id))
        return person

    def next_creation(self):
        with closing(self.drafts.connect()) as db:
            row = db.execute("""SELECT creation FROM credit_account WHERE origin=? AND station=?
                              AND json_extract(creation, '$.operator_id')=? AND creation_review IS NULL
                              AND creation_retry <= ? ORDER BY creation_retry, rowid LIMIT 1""",
                             (*self.scope, str(self.session.info.operator_id), time())).fetchone()
        return json.loads(row[0]) if row else None

    def defer_creation(self, command):
        with closing(self.drafts.connect()) as db, db:
            db.execute("""UPDATE credit_account SET creation_retry=?
                          WHERE origin=? AND station=? AND customer_id=? AND creation IS NOT NULL""",
                       (time() + 30, *self.scope, command["operation_id"]))

    def register_online(self, api, command):
        # El alta en línea no pasa por la cola offline. Conservar también un resultado incierto.
        with closing(self.drafts.connect()) as db, db:
            archive(db, "create_customer", command, None)
        identifier = api.create_customer(command)
        with closing(self.drafts.connect()) as db, db:
            archive(db, "create_customer", command, api.creation_received_at, identifier)
        return identifier

    def register(self, api, command):
        try:
            identifier = api.create_customer(command)
        except ArcaError as error:
            if (error.problem in (ArcaProblem.INVALID_REQUEST, ArcaProblem.CUSTOMER_CONFLICT, ArcaProblem.FORBIDDEN)
                    or error.status in (403, 422) or error.code in ("operation_id_conflict", "customer_conflict")):
                reason = "Alta rechazada. " + error.problem.value
                if error.code == "invalid_request":
                    reason = "Alta rechazada. Revisá el nombre, el alias y el teléfono."
                elif error.code == "customer_conflict":
                    reason = "Alta rechazada. Revisá si la persona ya tiene cuenta."
                elif error.code == "operation_id_conflict":
                    reason = "El ID del alta ya tiene otro contenido en ARCA."
                with closing(self.drafts.connect()) as db, db:
                    db.execute("""UPDATE credit_account SET creation_review=?
                                  WHERE origin=? AND station=? AND customer_id=? AND creation IS NOT NULL""",
                               (reason, *self.scope, command["operation_id"]))
                return None
            raise
        # Repetir el alta tras un corte devuelve el mismo ID central. Convertir
        # todas las referencias antes del primer intento de enviar un movimiento.
        local = command["operation_id"]
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            received = getattr(api, "creation_received_at", None)
            archive(db, "create_customer", command, received if isinstance(received, str) else None, identifier)
            if not db.execute("""SELECT 1 FROM credit_account WHERE origin=? AND station=? AND customer_id=?
                                 AND creation IS NOT NULL""", (*self.scope, local)).fetchone():
                return identifier
            db.execute("""DELETE FROM credit_account WHERE origin=? AND station=? AND customer_id=?
                          AND creation IS NULL""", (*self.scope, identifier))
            db.execute("""UPDATE credit_account SET customer_id=?, creation=NULL
                          WHERE origin=? AND station=? AND customer_id=?""", (identifier, *self.scope, local))
            # Una copia recuperada puede ser anterior al alta y al envío de la venta.
            # Después de asociar el ID real, consultar su recibo antes de volver a enviar.
            db.execute("""UPDATE credit_operation SET command=json_set(command, '$.customer_id', ?),
                          attempts=CASE WHEN EXISTS (SELECT 1 FROM recovery) THEN 1 ELSE 0 END
                          WHERE origin=? AND json_extract(command, '$.station_id')=?
                          AND json_extract(command, '$.customer_id')=? AND attempts=0""",
                       (identifier, *self.scope, local))
        return identifier
